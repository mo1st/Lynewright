// A form made from the JSON schema of a tool: texts, numbers, choices, yes or no, files, lists and
// groups inside each other. Where a schema says nothing, a person names the values; JSON is the last way.
import { useState, type ReactNode } from "react";
import { Plus, X } from "lucide-react";
import { Button, IconButton } from "../../ui/Button";
import { Checkbox, Input, Select } from "../../ui/FormControls";
import { FileChooser } from "../FileChooser";
import AnswerShape, { fitsAnswerShape } from "./AnswerShape";
import { EntryButtons, JsonBox, moved, NameField, NumberField, usedTwice, useRows } from "./boxes";
import { OWN_ARGUMENTS } from "./checks";
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { asObject, hasTemplate, inputName, isObject, text, wholePath, withField, words, type Json, type Stage } from "./model";
import { Field, useStageScope } from "./scope";
import { describePath } from "./values";
import { ReferenceField, TemplateField } from "./ValuePicker";
import styles from "./LineEditor.module.css";

/** Follow "#/…" references and unwrap "this or nothing", so that the form sees one plain schema. */
export function plainSchema(raw: unknown, root: unknown, depth = 0): Json {
  let schema = asObject(raw);
  if (depth > 8) return {};
  if (typeof schema.$ref === "string" && schema.$ref.startsWith("#/")) {
    const target = schema.$ref.slice(2).split("/").reduce<unknown>((current, part) => asObject(current)[decodeURIComponent(part).replace(/~1/g, "/").replace(/~0/g, "~")], root);
    const { $ref: _reference, ...rest } = schema;
    schema = { ...plainSchema(target, root, depth + 1), ...rest };
  }
  if (Array.isArray(schema.allOf)) {
    const parts = schema.allOf.map((part) => plainSchema(part, root, depth + 1));
    const { allOf: _parts, ...rest } = schema;
    schema = { ...Object.assign({}, ...parts), ...rest, properties: Object.assign({}, ...parts.map((part) => asObject(part.properties)), asObject(schema.properties)), required: [...parts.flatMap((part) => Array.isArray(part.required) ? part.required : []), ...(Array.isArray(schema.required) ? schema.required : [])] };
  }
  for (const key of ["anyOf", "oneOf"]) {
    const options = Array.isArray(schema[key]) ? (schema[key] as unknown[]).map((part) => plainSchema(part, root, depth + 1)).filter((part) => part.type !== "null") : [];
    if (options.length === 1) { const { [key]: _options, ...rest } = schema; schema = { ...options[0], ...rest }; }
  }
  return schema;
}
const typeName = (schema: Json): string => {
  const type = Array.isArray(schema.type) ? schema.type.find((item) => item !== "null") : schema.type;
  return text(type) || (schema.properties ? "object" : schema.items ? "array" : "");
};
const LONG_TEXT = /instruction|prompt|text|body|message|content|description|html|markdown|notes?$/i;
const isFile = (schema: Json) => ["lynewright-media", "lynewright-upload"].includes(text(schema.format));

type FieldProps = { name: string; label: string; schema: Json; root: unknown; value: unknown; required: boolean; error?: string; onChange: (value: unknown) => void };

function helpOf(schema: Json): string | undefined {
  const parts = [text(schema.description), schema.default !== undefined && typeof schema.default !== "object" ? `If left empty: ${schema.default === true ? "yes" : schema.default === false ? "no" : schema.default === "" ? "nothing" : text(schema.default)}.` : ""].filter(Boolean);
  return parts.join(" ") || undefined;
}

/** One input of a tool. */
export function SchemaField(props: FieldProps) {
  const schema = plainSchema(props.schema, props.root);
  const { value, label, required, error, onChange } = props;
  const type = typeName(schema);
  const help = helpOf(schema);
  const shown = required ? `${label} (required)` : label;
  const set = (next: unknown) => onChange(next === "" ? undefined : next);
  // A value from somewhere else fits every kind of field.
  if (wholePath(value) !== null && (type !== "string" && type !== "" || isFile(schema))) return <ReferenceField label={label} required={required} value={String(value)} help={help} error={error} want={type === "array" ? "list" : "any"} clearable onChange={set} />;
  if (isFile(schema)) return <FileField {...props} help={help} />;
  if (Array.isArray(schema.enum) || "const" in schema) return <EnumField {...props} options={Array.isArray(schema.enum) ? schema.enum : [schema.const]} titles={asObject(schema["x-titles"])} help={help} />;
  if (type === "boolean") return <WithValue {...props}><Field label={label} required={required} help={help} error={error}>{(control) =>
    <Select {...control} aria-label={shown} value={typeof value === "boolean" ? String(value) : ""} onChange={(event) => onChange(event.target.value === "" ? undefined : event.target.value === "true")}><option value="">{required ? "Choose…" : "Leave as it is"}</option><option value="true">Yes</option><option value="false">No</option></Select>}</Field></WithValue>;
  if (type === "integer" || type === "number") return <WithValue {...props}><NumberField label={label} ariaLabel={shown} required={required} whole={type === "integer"} value={typeof value === "number" ? value : undefined} help={help} error={error}
    min={typeof schema.minimum === "number" ? schema.minimum : undefined} max={typeof schema.maximum === "number" ? schema.maximum : undefined} onChange={onChange} /></WithValue>;
  if (type === "array") return <ListField {...props} schema={schema} help={help} />;
  if (type === "object") return <GroupField {...props} schema={schema} help={help} />;
  if (type === "string" || typeof value === "string") {
    const limit = typeof schema.maxLength === "number" ? schema.maxLength : 0;
    const long = limit > 300 || !limit && LONG_TEXT.test(props.name) || typeof value === "string" && value.includes("\n");
    return <TemplateField label={label} ariaLabel={shown} required={required} help={help} error={error} multiline={long} className={long ? styles.wide : undefined} value={text(value)} placeholder={Array.isArray(schema.examples) ? text(schema.examples[0]) : ""} onChange={set} />;
  }
  return <FreeValue label={label} value={value} required={required} help={help} error={error} onChange={onChange} />;
}

/** A small way to take the value from an earlier step instead of setting it by hand. */
function WithValue({ label, value, onChange, children }: Pick<FieldProps, "label" | "value" | "onChange"> & { children: ReactNode }) {
  return <div className={styles.template}>{children}{value === undefined ? <PickButton label={label} onPick={onChange} /> : null}</div>;
}
function PickButton({ label, onPick, want = "any" }: { label: string; onPick: (value: string) => void; want?: "any" | "list" }) {
  return <span className={styles.pick}><ReferenceField label={`Take ${label} from a step`} value="" want={want} onChange={onPick} /></span>;
}

function EnumField({ label, value, required, error, onChange, options, titles, help }: FieldProps & { options: unknown[]; titles: Json; help?: string }) {
  const known = options.findIndex((item) => item === value);
  const own = value !== undefined && known < 0;
  const { definition } = useStageScope();
  const path = wholePath(value);
  return <WithValue label={label} value={value} onChange={onChange}><Field label={label} required={required} help={help} error={error}>{(control) => <Select {...control} aria-label={required ? `${label} (required)` : label} value={own ? "own" : known < 0 ? "" : String(known)} onChange={(event) => { if (event.target.value !== "own") onChange(event.target.value === "" ? undefined : options[Number(event.target.value)]); }}>
    <option value="">{required ? "Choose…" : "Leave as it is"}</option>
    {own ? <option value="own">{path ? describePath(path, definition.stages) : text(value) || "Another value"}</option> : null}
    {options.map((item, index) => <option key={index} value={index}>{text(titles[text(item)]) || (item === null ? "Nothing" : text(item) || JSON.stringify(item))}</option>)}
  </Select>}</Field></WithValue>;
}

function FileField({ label, value, required, error, onChange, help }: FieldProps & { help?: string }) {
  const stored = text(value);
  const isStored = Boolean(stored) && !hasTemplate(value);
  const [open, setOpen] = useState(isStored);
  return <div className={styles.template}>
    <ReferenceField label={label} required={required} help={help ?? "A file from a start value or an earlier step."} error={error} value={hasTemplate(value) ? stored : ""} onChange={onChange} />
    {open || isStored ? <FileChooser label={`Always the same file for ${label}`} value={isStored ? stored : ""} onChange={(next) => onChange(next || undefined)} />
      : <Button variant="ghost" size="sm" onClick={() => setOpen(true)}>Always use the same file<span className="sr-only"> for {label}</span></Button>}
  </div>;
}

function emptyOf(schema: Json, root: unknown): unknown {
  const type = typeName(plainSchema(schema, root));
  return type === "object" ? {} : type === "array" ? [] : "";
}

function ListField({ name, label, schema, root, value, required, error, onChange, help }: FieldProps & { help?: string }) {
  const entries = Array.isArray(value) ? value : [];
  const itemSchema = plainSchema(schema.items, root);
  const plainText = typeName(itemSchema) === "string" && !Array.isArray(itemSchema.enum) && !isFile(itemSchema);
  if (value !== undefined && !Array.isArray(value)) return <FreeValue label={label} value={value} required={required} help={help} error={error} onChange={onChange} />;
  if (Array.isArray(itemSchema.enum) && !entries.some((entry) => !(itemSchema.enum as unknown[]).includes(entry))) {
    return <fieldset className={styles.group}><legend>{required ? `${label} (required)` : label}</legend>{help ? <p className={styles.note}>{help}</p> : null}{error ? <p className={styles.error} role="alert">{error}</p> : null}
      <div className={styles.row}>{(itemSchema.enum as unknown[]).map((option) => <Checkbox key={text(option)} label={text(option)} checked={entries.includes(option)} onChange={(event) => { const next = event.target.checked ? [...entries, option] : entries.filter((entry) => entry !== option); onChange(next.length ? next : undefined); }} />)}</div></fieldset>;
  }
  const change = (next: unknown[]) => onChange(next.length ? next : undefined);
  return <fieldset className={styles.group}><legend>{required ? `${label} (required)` : label}</legend>
    {help ? <p className={styles.note}>{help}</p> : null}
    {error ? <p className={styles.error} role="alert">{error}</p> : null}
    {entries.map((entry, index) => {
      const entryName = `${label} ${index + 1}`;
      const only = isObject(entry) ? wholePath(entry.$when) : null;
      const update = (next: unknown) => change(entries.map((item, position) => position === index ? next ?? (plainText ? "" : emptyOf(itemSchema, root)) : item));
      return <div className={styles.entry} key={index}>
        <div className={styles.entryBody}>
          {only ? <OnlyWhen path={only} /> : null}
          {isObject(entry) && only ? <SchemaField name={name} label={entryName} schema={itemSchema} root={root} required={false} value={withField(entry, "$when", undefined)} onChange={(next) => update({ $when: entry.$when, ...asObject(next) })} />
            : <SchemaField name={plainText ? "entry" : name} label={entryName} schema={itemSchema} root={root} required={false} value={entry === "" && !plainText ? undefined : entry} onChange={update} />}
        </div>
        <EntryButtons name={entryName} index={index} count={entries.length} onMove={(offset) => change(moved(entries, index, offset))} onRemove={() => change(entries.filter((_, position) => position !== index))} />
      </div>;
    })}
    <div className={styles.row}><Button variant="secondary" size="sm" icon={<Plus size={14} aria-hidden="true" />} onClick={() => change([...entries, emptyOf(itemSchema, root)])}>Add {entries.length ? "another" : "one"}<span className="sr-only"> to {label}</span></Button>
      {!entries.length ? <PickButton label={label} want="list" onPick={onChange} /> : null}</div>
  </fieldset>;
}
function OnlyWhen({ path }: { path: string }) {
  const { definition } = useStageScope();
  return <p className={styles.note}>Used only when {describePath(path, definition.stages)} is there.</p>;
}

function GroupField({ name, label, schema, root, value, required, error, onChange, help }: FieldProps & { help?: string }) {
  const properties = asObject(schema.properties);
  const extra = isObject(schema.additionalProperties) && Object.keys(schema.additionalProperties).length ? schema.additionalProperties : undefined;
  if (value !== undefined && !isObject(value)) return <FreeValue label={label} value={value} required={required} help={help} error={error} onChange={onChange} />;
  const group = asObject(value);
  const body = Object.keys(properties).length ? <SchemaFields schema={schema} root={root} value={group} onChange={(next) => onChange(Object.keys(next).length || required ? next : undefined)} />
    : extra ? <NamedValues label={label} value={group} schema={extra} root={root} onChange={(next) => onChange(Object.keys(next).length ? next : undefined)} />
      : /schema$/i.test(name) && fitsAnswerShape(value) ? <AnswerShape value={group} onChange={onChange} />
        : <NamedValues label={label} value={group} onChange={(next) => onChange(Object.keys(next).length ? next : undefined)} />;
  return <fieldset className={styles.group}><legend>{required ? `${label} (required)` : label}</legend>
    {help ? <p className={styles.note}>{help}</p> : null}
    {error ? <p className={styles.error} role="alert">{error}</p> : null}
    {body}
    {value === undefined ? <PickButton label={label} onPick={onChange} /> : null}
    {!Object.keys(properties).length ? <JsonWay label={label} value={value} placeholder="{}" onValue={onChange} /> : null}
  </fieldset>;
}
export function JsonWay({ label, value, placeholder, onValue }: { label: string; value: unknown; placeholder?: string; onValue: (value: unknown) => void }) {
  return <details className={styles.more}><summary>Write {label} as JSON, for experts</summary><JsonBox label={label} value={value} placeholder={placeholder} onValue={onValue} /></details>;
}

/** The four parts of a web request. A person fills in the inputs, not the parts, so the parts have no frame of their own. */
const CALL_PARTS = ["path", "query", "headers", "body"];
/** A group that takes nothing at all. */
const takesNothing = (schema: Json) => typeName(schema) === "object" && schema.additionalProperties === false && !Object.keys(asObject(schema.properties)).length;

/** All inputs of a tool. What the schema does not name stays, and can be seen and removed. */
export function SchemaFields({ schema, root, value, onChange, errorOf = () => undefined }: { schema: Json; root?: unknown; value: Json; onChange: (value: Json) => void; errorOf?: (name: string) => string | undefined }) {
  const properties = asObject(schema.properties);
  const required = Array.isArray(schema.required) ? schema.required : [];
  const top = root === undefined;
  const plain = (name: string) => plainSchema(properties[name], root ?? schema);
  const all = Object.keys(properties).filter((name) => name in value || !(top && OWN_ARGUMENTS.includes(name)) && !takesNothing(plain(name)));
  const isCall = top && CALL_PARTS.every((name) => name in properties);
  const parts = all.filter((name) => isCall && CALL_PARTS.includes(name) && Object.keys(asObject(plain(name).properties)).length && (value[name] === undefined || isObject(value[name])));
  const names = all.filter((name) => !parts.includes(name));
  const unknown = Object.keys(value).filter((name) => !(name in properties) && name !== "$when");
  // The file that a program works on is its main input, also when the program could do without. "file_2" is one more of the same.
  const main = (name: string) => required.includes(name) || isFile(plain(name)) && !/_\d+$/.test(name);
  const first = names.filter((name) => main(name) || name in value);
  const field = (name: string) => {
    const own = asObject(properties[name]);
    return <SchemaField key={name} name={name} label={inputName(name, own)} schema={own} root={root ?? schema} required={required.includes(name) && !(top && OWN_ARGUMENTS.includes(name))} value={value[name]} error={errorOf(name)} onChange={(next) => onChange(withField(value, name, next))} />;
  };
  // An optional input may move into view when it gets a value. It must not move while a person types in it.
  const [opened] = useState(() => new Set(first));
  const visible = names.filter((name) => opened.has(name) || main(name));
  const hidden = names.filter((name) => !visible.includes(name));
  const few = hidden.length <= 3 && visible.length + hidden.length <= 5;
  const part = (name: string) => {
    const error = errorOf(name);
    return <div className={styles.wide} key={name}>{error ? <p className={styles.error} role="alert">{error}</p> : null}
      <SchemaFields schema={plain(name)} root={root ?? schema} value={asObject(value[name])} onChange={(next) => onChange(withField(value, name, Object.keys(next).length || required.includes(name) ? next : undefined))} /></div>;
  };
  return <div className={styles.fields}>
    {parts.map(part)}
    {(few ? names : visible).map(field)}
    {!few && hidden.length ? <details className={styles.more}><summary>{hidden.length} more {hidden.length === 1 ? "input" : "inputs"} you may set{hidden.some((name) => name in value) ? ` (${hidden.filter((name) => name in value).length} set)` : ""}</summary><div className={styles.fields}>{hidden.map(field)}</div></details> : null}
    {unknown.length ? <fieldset className={styles.group}><legend>Other inputs</legend>{unknown.map((name) => <div className={styles.entry} key={name}><div className={styles.entryBody}><FreeValue label={words(name)} value={value[name]} error={errorOf(name)} onChange={(next) => onChange(withField(value, name, next))} /></div><IconButton label={`Remove ${words(name)}`} onClick={() => onChange(withField(value, name, undefined))}><X size={16} aria-hidden="true" /></IconButton></div>)}</fieldset> : null}
  </div>;
}

export type FreeKind = "text" | "number" | "boolean" | "nothing" | "list" | "group";
const FREE_KINDS: Array<[FreeKind, string]> = [["text", "Text or a value"], ["number", "Number"], ["boolean", "Yes or no"], ["list", "List"], ["group", "Group of values"], ["nothing", "Nothing"]];
const freeKind = (value: unknown): FreeKind => value === null ? "nothing" : Array.isArray(value) ? "list" : typeof value === "object" ? "group" : typeof value === "number" ? "number" : typeof value === "boolean" ? "boolean" : "text";
const FREE_START: Record<FreeKind, unknown> = { text: "", number: undefined, boolean: true, nothing: null, list: [""], group: {} };

/** A value whose kind nobody declared: the person says what it is. `simple` leaves out lists, groups and inserted values. */
export function FreeValue({ label, value, onChange, help, error, required, simple = false, usual }: { label: string; value: unknown; onChange: (value: unknown) => void; help?: string; error?: string; required?: boolean; simple?: boolean; /** The kind of an empty value. */ usual?: FreeKind }) {
  const [chosen, setChosen] = useState<FreeKind | null>(null);
  // An empty number box is still a number box.
  const kind = value === undefined ? chosen ?? usual ?? "text" : freeKind(value);
  const pick = (next: FreeKind) => { setChosen(next); onChange(FREE_START[next]); };
  const kinds = simple ? FREE_KINDS.filter(([item]) => !["list", "group"].includes(item) || item === kind) : FREE_KINDS;
  return <div className={styles.free}>
    {kind === "text" ? simple ? <SimpleText label={label} value={text(value)} help={help} error={error} required={required} onChange={onChange} /> : <TemplateField label={label} value={text(value)} help={help} error={error} required={required} multiline={text(value).length > 80} onChange={onChange} />
      : kind === "number" ? <NumberField label={label} value={typeof value === "number" ? value : undefined} help={help} error={error} required={required} onChange={onChange} />
        : kind === "boolean" ? <Field label={label} help={help} error={error} required={required}>{(control) => <Select {...control} value={typeof value === "boolean" ? String(value) : ""} onChange={(event) => onChange(event.target.value === "true")}>{typeof value === "boolean" ? null : <option value="">Choose…</option>}<option value="true">Yes</option><option value="false">No</option></Select>}</Field>
          : kind === "list" ? <ListField name="entry" label={label} schema={{}} root={{}} value={value} required={Boolean(required)} help={help} error={error} onChange={(next) => onChange(next ?? [])} />
            : kind === "group" ? <fieldset className={styles.group}><legend>{label}</legend><NamedValues label={label} value={asObject(value)} onChange={onChange} /></fieldset>
              : <Field label={label} help={help} error={error}>{(control) => <output {...control} aria-invalid={undefined} className={styles.nothing}>Nothing</output>}</Field>}
    <label className={styles.kind}><span className="sr-only">Kind of value for {label}</span><Select value={kind} onChange={(event) => pick(event.target.value as FreeKind)}>{kinds.map(([item, name]) => <option key={item} value={item}>{simple && item === "text" ? "Text" : name}</option>)}</Select></label>
  </div>;
}
function SimpleText({ label, value, onChange, help, error, required }: { label: string; value: string; onChange: (value: string) => void; help?: string; error?: string; required?: boolean }) {
  return <Field label={label} help={help} error={error} required={required}>{(control) => <Input {...control} value={value} onChange={(event) => onChange(event.target.value)} />}</Field>;
}

type Row = { name: string; value: unknown };
const readRows = (value: Json): Row[] => Object.entries(value).map(([name, item]) => ({ name, value: item }));
/** The first row with a name counts. */
const writeRows = (rows: Row[]): Json => { const result: Json = {}; for (const row of rows) if (row.name && !(row.name in result)) result[row.name] = row.value; return result; };

/** Values that a person names. */
export function NamedValues({ label, value, onChange, schema, root }: { label: string; value: Json; onChange: (value: Json) => void; schema?: Json; root?: unknown }) {
  const [rows, change] = useRows(value, readRows, writeRows, onChange);
  const update = (index: number, part: Partial<Row>) => change(rows.map((row, position) => position === index ? { ...row, ...part } : row));
  return <div className={styles.entries}>
    {rows.map((row, index) => {
      const name = row.name ? words(row.name) : `value ${index + 1}`;
      return <div className={styles.entry} key={index}>
        <div className={`${styles.entryBody} ${styles.named}`}>
          <NameField label="Name" ariaLabel={`Name of ${label} ${index + 1}`} error={usedTwice(rows, index)} value={row.name} onChange={(next) => update(index, { name: next })} />
          {schema ? <SchemaField name={row.name || "value"} label={`Value of ${name}`} schema={schema} root={root} required={false} value={row.value} onChange={(next) => update(index, { value: next ?? "" })} /> : <FreeValue label={`Value of ${name}`} value={row.value} onChange={(next) => update(index, { value: next ?? "" })} />}
        </div>
        <EntryButtons name={name} index={index} count={rows.length} onRemove={() => change(rows.filter((_, position) => position !== index))} />
      </div>;
    })}
    <Button variant="secondary" size="sm" icon={<Plus size={14} aria-hidden="true" />} onClick={() => change([...rows, { name: "", value: "" }])}>Add a value<span className="sr-only"> to {label}</span></Button>
  </div>;
}

/** The start values that a step hands to a tool as a file. */
export function fileStartValues(stages: Stage[], operations: ProductionOperation[]): Set<string> {
  const found = new Set<string>();
  const look = (raw: unknown, root: unknown, value: unknown) => {
    const schema = plainSchema(raw, root);
    const name = isFile(schema) ? /^run\.vars\.([^.?]+)\??$/.exec(wholePath(value) ?? "")?.[1] : undefined;
    if (name) found.add(name);
    if (isObject(value)) for (const [key, child] of Object.entries(asObject(schema.properties))) if (key in value) look(child, root, value[key]);
    if (Array.isArray(value)) value.forEach((item) => look(schema.items, root, item));
  };
  for (const stage of stages) {
    const tool = operations.find((item) => stage.operation_id && item.operation_id === stage.operation_id) ?? operations.find((item) => item.contract === stage.contract && item.operation === stage.operation);
    if (tool?.schema) look(tool.schema, tool.schema, stage.args_template);
  }
  return found;
}
