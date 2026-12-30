// The form of each kind of step. Each one changes only its own fields and keeps all others.
import { Plus, X } from "lucide-react";
import type { ReactNode } from "react";
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { Badge } from "../../ui/DataDisplay";
import { Button, IconButton } from "../../ui/Button";
import { Checkbox, Input, Select } from "../../ui/FormControls";
import { DurationField, EntryButtons, JsonBox, moved, NameField, NumberField, usedTwice, useRows } from "./boxes";
import { applyMap } from "./mapPreview";
import { argumentsOf, asObject, isObject, plainPath, rerunTargets, short, stageName, stageOperation, template, text, wholePath, withArguments, withField, withOperation, withoutFields, words, type Json, type Stage } from "./model";
import { FreeValue, NamedValues, SchemaFields, type FreeKind } from "./SchemaFields";
import { Field, StageScopeProvider, useProblem, useStageScope, useStagesBefore } from "./scope";
import { comparisonWords } from "./sentences";
import { itemOf, itemOptions, mappedShape, sampleOf, typeOf, type ValueType } from "./values";
import { ReferenceField, TemplateField } from "./ValuePicker";
import styles from "./LineEditor.module.css";

export type FormProps = { stage: Stage; onChange: (stage: Stage) => void };
const set = (stage: Stage, key: string, value: unknown) => withField(stage, key, value) as Stage;
const numberOf = (value: unknown) => typeof value === "number" ? value : undefined;

/** Inside a step that repeats, a value may also come from the item. */
function WithItem({ list, children }: { list: unknown; children: ReactNode }) {
  const scope = useStageScope();
  return <StageScopeProvider value={{ ...scope, item: itemOf(list, scope.definition.stages.slice(0, scope.index), scope.operations, scope.samples) }}>{children}</StageScopeProvider>;
}

function ToolSelect({ label, value, unknown, onPick, error }: { label: string; value: string; unknown: string; onPick: (operation: ProductionOperation | undefined) => void; error?: string }) {
  const { operations, toolsLoading } = useStageScope();
  const groups = new Map<string, ProductionOperation[]>();
  for (const operation of operations) groups.set(operation.contract, [...(groups.get(operation.contract) ?? []), operation]);
  return <Field label={label} required error={error} help={operations.length ? undefined : toolsLoading ? "Loading the tools…" : "No tool is switched on in this project yet. Add one under Catalogue."}>{(control) => <Select {...control} aria-label={label} value={value || (unknown ? "unknown" : "")} onChange={(event) => onPick(operations.find((item) => item.operation_id === event.target.value))}>
    <option value="">Choose a tool…</option>
    {unknown ? <option value="unknown">{unknown}{toolsLoading ? "" : " (not switched on)"}</option> : null}
    {[...groups].map(([contract, items]) => <optgroup key={contract} label={words(contract.replace(/^lynewright\.(tools\.)?/, ""))}>{items.map((item) => <option key={item.operation_id} value={item.operation_id}>{words(item.operation)}</option>)}</optgroup>)}
  </Select>}</Field>;
}

export function ToolForm({ stage, onChange }: FormProps) {
  const scope = useStageScope();
  const operation = stageOperation(stage, scope.operations);
  const args = argumentsOf(stage);
  const named = text(stage.operation) || text(stage.operation_id);
  const errorOf = (name: string) => scope.problems.find((problem) => problem.field === `args.${name}`)?.message;
  return <>
    <ToolSelect label="Tool" value={operation?.operation_id ?? ""} unknown={!operation && named ? words(named) : ""} error={useProblem("operation")} onPick={(next) => onChange(withOperation(stage, next))} />
    {operation ? <div className={styles.about}>{operation.description ? <p>{operation.description}</p> : null}<small>{operation.contract} · {operation.operation} · {operation.kind}</small></div> : null}
    {typeof args === "string" ? <ReferenceField label="All inputs from" value={args} clearable onChange={(next) => onChange(withArguments(stage, next || {}))} />
      : operation && Object.keys(operation.schema?.properties ?? {}).length ? <SchemaFields key={operation.operation_id} schema={operation.schema as Json} value={asObject(args)} errorOf={errorOf} onChange={(next) => onChange(withArguments(stage, next))} />
        : operation && !Object.keys(asObject(args)).length && operation.schema?.additionalProperties === false ? <p className={styles.note}>This tool needs no input.</p>
          : operation || Object.keys(asObject(args)).length ? <><p className={styles.note}>{operation ? "This tool does not say what it needs. Name the inputs yourself." : "These inputs are kept as they are."}</p><NamedValues label="the inputs" value={asObject(args)} onChange={(next) => onChange(withArguments(stage, next))} /></> : null}
    {stage.kind === "async_operation" && !operation?.async ? <StatusForm stage={stage} onChange={onChange} /> : null}
  </>;
}

/** A tool that does not declare how to ask whether it is ready: a person names the second tool. */
function StatusForm({ stage, onChange }: FormProps) {
  const scope = useStageScope();
  const current = asObject(stage.status_operation);
  const operation = stageOperation(current, scope.operations);
  const args = stage.status_args_template;
  const inputs = Object.keys(operation?.schema?.properties ?? {});
  return <fieldset className={styles.group}><legend>How to know that the job is ready</legend>
    <ToolSelect label="Tool that answers how far the job is" value={operation?.operation_id ?? ""} unknown={!operation && text(current.operation) ? words(text(current.operation)) : ""} error={useProblem("status_operation")} onPick={(next) => {
      const cleared = withoutFields(stage, ["status_args_template", "status_ref_field"]);
      onChange(set(cleared, "status_operation", next ? { contract: next.contract, operation: next.operation, operation_id: next.operation_id } : undefined));
    }} />
    <NameField label="Where the first answer has the number of the job" value={text(stage.async_ref_path)} placeholder="job_id" onChange={(next) => {
      const field = text(stage.status_ref_field) || inputs[0];
      const changed = set(stage, "async_ref_path", next || undefined);
      onChange(next && field && (args === undefined || isObject(args)) ? { ...changed, status_args_template: { ...asObject(args), [field]: template(`stages.${stage.id}.output.${next}`) }, status_ref_field: field } : changed);
    }} />
    {inputs.length ? <Field label="Input that takes the number of the job">{(control) => <Select {...control} value={text(stage.status_ref_field)} onChange={(event) => {
      const rest = isObject(args) ? withField(args, text(stage.status_ref_field), undefined) : {};
      onChange({ ...stage, status_ref_field: event.target.value, status_args_template: { ...rest, [event.target.value]: template(`stages.${stage.id}.output.${text(stage.async_ref_path) || "job_id"}`) } });
    }}><option value="" disabled>Choose…</option>{inputs.map((name) => <option key={name} value={name}>{words(name)}</option>)}</Select>}</Field> : null}
  </fieldset>;
}

export function ForEachForm({ stage, onChange }: FormProps) {
  return <>
    <ReferenceField label="The list" required want="list" source="outside" help="The tool below is called once for every item of it." error={useProblem("items")} value={text(stage.items)} onChange={(next) => onChange(set(stage, "items", next))} />
    <WithItem list={stage.items}><ToolForm stage={stage} onChange={onChange} /></WithItem>
    <div className={styles.fields}>
      <NumberField label="How many at once" whole min={1} max={10} placeholder="1" value={numberOf(stage.concurrency)} error={useProblem("concurrency")} onChange={(next) => onChange(set(stage, "concurrency", next))} />
      <NumberField label="The most items" whole min={1} max={500} placeholder="100" value={numberOf(stage.max_items)} error={useProblem("max_items")} onChange={(next) => onChange(set(stage, "max_items", next))} />
      <Field label="When one item fails">{(control) => <Select {...control} value={text(stage.on_item_error) || "continue"} onChange={(event) => onChange(set(stage, "on_item_error", event.target.value))}>
        <option value="continue">Finish the others, then ask me</option><option value="stop">Stop and leave out the rest</option><option value="ignore">Go on without it</option>
      </Select>}</Field>
    </div>
  </>;
}

type FieldRow = { name: string; value: unknown; fixed: boolean };
const readFields = (value: Json): FieldRow[] => Object.entries(value).map(([name, item]) => ({ name, value: item, fixed: wholePath(item) === null }));
/** A row whose place in the item is not chosen yet has no value to store. */
const writeFields = (rows: FieldRow[]): Json => { const result: Json = {}; for (const row of rows) if (row.name && (row.fixed || row.value) && !(row.name in result)) result[row.name] = row.value; return result; };
const FREE_OF: Partial<Record<ValueType, FreeKind>> = { number: "number", boolean: "boolean" };

export function MapForm({ stage, onChange }: FormProps) {
  return <>
    <ReferenceField label="The list" required want="list" source="outside" error={useProblem("items")} value={text(stage.items)} onChange={(next) => onChange(set(stage, "items", next))} />
    <WithItem list={stage.items}><MapParts stage={stage} onChange={onChange} /></WithItem>
  </>;
}
function MapParts({ stage, onChange }: FormProps) {
  const { item = {} } = useStageScope();
  const fields = asObject(stage.fields);
  const [rows, change] = useRows(fields, readFields, writeFields, (next) => onChange(set(stage, "fields", next)));
  const update = (index: number, part: Partial<FieldRow>) => change(rows.map((row, position) => position === index ? { ...row, ...part } : row));
  const known = itemOptions(item).filter((option) => option.path.split(".").length === 2 && !(option.path.split(".")[1] in fields));
  const results = itemOptions({ schema: mappedShape(fields, item) }).map((option) => ({ path: option.path.slice(5), label: option.label, type: option.type }));
  const where = asObject(stage.where);
  const sort = asObject(stage.sort);
  const typeOfField = (path: string) => results.find((option) => option.path === path)?.type ?? "unknown";
  const choices = (current: string) => <><option value="">{results.length ? "Choose…" : "First choose the fields"}</option>{current && !results.some((option) => option.path === current) ? <option value={current}>{current}</option> : null}{results.map((option) => <option key={option.path} value={option.path}>{option.label}</option>)}</>;
  const error = useProblem("fields");
  return <>
    <fieldset className={styles.group}><legend>What to keep of each item</legend>
      <p className={styles.note}>Give each field a name, and say where its value comes from.</p>
      {error ? <p className={styles.error} role="alert">{error}</p> : null}
      {rows.map((row, index) => {
        const name = row.name || `field ${index + 1}`;
        return <div className={styles.entry} key={index}><div className={`${styles.entryBody} ${styles.named}`}>
          <NameField label="Name" ariaLabel={`Name of field ${index + 1}`} value={row.name} error={usedTwice(rows, index)} onChange={(next) => update(index, { name: next })} />
          {row.fixed ? <FreeValue simple label={`Fixed value of ${name}`} value={row.value} onChange={(next) => update(index, { value: next ?? "" })} />
            : <ReferenceField label={`Value of ${name}`} source="item" error={row.name && !row.value ? "Choose where it comes from. Until then this field is left out." : undefined} value={text(row.value)} onChange={(next) => update(index, { value: next, ...(row.name ? {} : { name: next.replace(/[{}]/g, "").split(".").pop() }) })} />}
          <Button variant="ghost" size="sm" onClick={() => update(index, { value: "", fixed: !row.fixed })}>{row.fixed ? "Take it from the item" : "Use a fixed value"}<span className="sr-only"> for {name}</span></Button>
        </div><EntryButtons name={name} index={index} count={rows.length} onMove={(offset) => change(moved(rows, index, offset))} onRemove={() => change(rows.filter((_, position) => position !== index))} /></div>;
      })}
      <div className={styles.row}><Button variant="secondary" size="sm" icon={<Plus size={14} aria-hidden="true" />} onClick={() => change([...rows, { name: "", value: "", fixed: false }])}>Add a field</Button>
        {known.length ? <Button variant="ghost" size="sm" onClick={() => change([...rows.filter((row) => row.name || row.value), ...known.map((option) => ({ name: option.path.slice(5), value: template(option.path), fixed: false }))])}>Take over all {known.length > 1 ? `${known.length} fields` : ""}</Button> : null}</div>
    </fieldset>
    <fieldset className={styles.group}><legend>Which items to keep</legend>
      <Checkbox label="Keep only some items" checked={isObject(stage.where)} onChange={(event) => onChange(set(stage, "where", event.target.checked ? { path: "", op: "exists" } : undefined))} />
      {isObject(stage.where) ? <div className={styles.fields}>
        <Field label="Field to compare" error={useProblem("where")}>{(control) => <Select {...control} value={text(where.path)} onChange={(event) => {
          const kept = "value" in where && FREE_OF[typeOfField(event.target.value)] && typeof where.value !== typeOfField(event.target.value) ? withField(where, "value", undefined) : where;
          onChange(set(stage, "where", { ...kept, path: event.target.value }));
        }}>{choices(text(where.path))}</Select>}</Field>
        <Field label="Comparison">{(control) => <Select {...control} value={text(where.op)} onChange={(event) => onChange(set(stage, "where", withField({ ...where, op: event.target.value }, "value", event.target.value === "exists" ? undefined : where.value)))}>{["=", "!=", ">", ">=", "<", "<=", "exists"].map((op) => <option key={op} value={op}>{comparisonWords(op)}</option>)}</Select>}</Field>
        {where.op !== "exists" ? <FreeValue key={text(where.path)} simple label="Compare with" usual={FREE_OF[typeOfField(text(where.path))]} value={where.value} onChange={(next) => onChange(set(stage, "where", withField(where, "value", next)))} /> : null}
      </div> : null}
    </fieldset>
    <div className={styles.fields}>
      <Field label="Sort by" error={useProblem("sort")}>{(control) => <Select {...control} value={isObject(stage.sort) ? text(sort.path) : ""} onChange={(event) => onChange(set(stage, "sort", event.target.value ? { order: "asc", ...sort, path: event.target.value } : undefined))}>{results.length ? <option value="">Keep the order</option> : null}{results.length ? null : choices("")}{text(sort.path) && !results.some((option) => option.path === sort.path) ? <option value={text(sort.path)}>{text(sort.path)}</option> : null}{results.map((option) => <option key={option.path} value={option.path}>{option.label}</option>)}</Select>}</Field>
      {isObject(stage.sort) ? <Field label="Order">{(control) => <Select {...control} value={sort.order === "desc" ? "desc" : "asc"} onChange={(event) => onChange(set(stage, "sort", { ...sort, order: event.target.value }))}><option value="asc">Lowest or A first</option><option value="desc">Highest or Z first</option></Select>}</Field> : null}
      <NumberField label="Keep at most" whole min={1} max={500} placeholder="All" value={numberOf(stage.limit)} error={useProblem("limit")} onChange={(next) => onChange(set(stage, "limit", next))} />
    </div>
    <MapPreview stage={stage} />
  </>;
}
function MapPreview({ stage }: { stage: Stage }) {
  const { samples, definition } = useStageScope();
  const path = wholePath(stage.items);
  const items = path ? sampleOf(path, samples, definition.stages) : undefined;
  const names = Object.keys(asObject(stage.fields));
  if (!path || !names.length) return null;
  if (!Array.isArray(items)) return <p className={styles.note}>After the first run, you see here what this step keeps.</p>;
  const kept = applyMap(stage, items);
  return <section className={styles.preview} aria-label="Preview with the last run"><p>With the data of the last run: {items.length} in, <strong>{kept.length} out</strong>.</p>
    {kept.length ? <div className={styles.previewTable} role="region" aria-label="Items that stay" tabIndex={0}><table><thead><tr>{names.map((name) => <th key={name} scope="col">{name}</th>)}</tr></thead><tbody>{kept.slice(0, 5).map((row, index) => <tr key={index}>{names.map((name) => <td key={name}>{short(row[name] === null ? "" : typeof row[name] === "object" ? JSON.stringify(row[name]) : String(row[name]), 60)}</td>)}</tr>)}</tbody></table></div> : null}
    {kept.length > 5 ? <small>and {kept.length - 5} more</small> : null}
  </section>;
}

export function ConditionForm({ stage, onChange }: FormProps) {
  const scope = useStageScope();
  const when = asObject(stage.when);
  const test = "equals" in when ? "equals" : when.truthy === false ? "empty" : "filled";
  const change = (next: Json) => onChange(set(stage, "when", next));
  const type = text(when.path) ? typeOf(text(when.path), scope.definition.stages, scope.operations, scope.samples) : "unknown";
  return <>
    <ReferenceField label="Look at" required braces={false} source="outside" error={useProblem("when.path")} value={text(when.path)} onChange={(next) => change({ ...when, path: next })} />
    <div className={styles.fields}>
      <Field label="Go on if it">{(control) => <Select {...control} value={test} onChange={(event) => {
        const rest = withoutFields(when, ["equals", "truthy"]);
        change(event.target.value === "equals" ? { ...rest, equals: type === "boolean" ? true : type === "number" ? 0 : "" } : { ...rest, truthy: event.target.value === "filled" });
      }}><option value="filled">is there (not empty, not 0, not “no”)</option><option value="empty">is empty, 0 or “no”</option><option value="equals">is exactly</option></Select>}</Field>
      {test === "equals" ? <FreeValue simple label="This value" value={when.equals} onChange={(next) => change({ ...when, equals: next ?? "" })} /> : null}
      <Field label="Otherwise">{(control) => <Select {...control} value={when.action === "stop" ? "stop" : "skip"} onChange={(event) => change({ ...when, action: event.target.value })}><option value="stop">End the line here, without an error</option><option value="skip">Only note it, and go on</option></Select>}</Field>
    </div>
  </>;
}

export function MessageForm({ stage, onChange }: FormProps) {
  return <>
    <TemplateField label="Title" value={text(stage.title)} placeholder="Optional" onChange={(next) => onChange(set(stage, "title", next || undefined))} />
    <TemplateField label="Message" multiline value={text(stage.message_template)} placeholder="For example: The report is ready." onChange={(next) => onChange(set(stage, "message_template", next))} />
  </>;
}

/** The person sees the first of these fields that is there. */
const TITLE_KEYS = ["label", "title", "name"];
const TEXT_KEYS = ["text", "caption", "description"];
const FILE_KEYS = ["media_refs", "media_id", "media", "artifacts"];
const keyOf = (item: Json, keys: string[]) => keys.find((key) => key in item) ?? keys[0];

type ShownMode = "own" | "list";
function ShownMode({ label, mode, options, onChange }: { label: string; mode: ShownMode; options: [string, string]; onChange: (mode: ShownMode) => void }) {
  return <Field label={label}>{(control) => <Select {...control} value={mode} onChange={(event) => onChange(event.target.value as ShownMode)}><option value="own">{options[0]}</option><option value="list">{options[1]}</option></Select>}</Field>;
}

function ShownItem({ item, name, onChange, file }: { item: Json; name: string; onChange: (item: Json) => void; file: boolean }) {
  const scope = useStageScope();
  const title = keyOf(item, TITLE_KEYS);
  const body = keyOf(item, TEXT_KEYS);
  const media = keyOf(item, FILE_KEYS);
  const others = Object.keys(item).filter((key) => ![title, body, "id", ...(file ? [media] : [])].includes(key));
  const write = (key: string, value: string) => onChange(key === title ? { ...item, [key]: value } : withField(item, key, value || undefined));
  const pickFile = (value: string) => {
    if (!value) return onChange(withoutFields(item, [media]));
    const path = wholePath(value) ?? "";
    // A list or a whole file has its own key. A text is the id of one file.
    const type = typeOf(path, scope.definition.stages, scope.operations, scope.samples);
    const key = /(^|[._])(media_id|artifact_id)$/.test(plainPath(path)) || type === "text" ? "media_id" : "media_refs";
    onChange({ ...withoutFields(item, [media]), [key]: value });
  };
  return <>
    <TemplateField label="Title" ariaLabel={`Title of ${name}`} value={text(item[title])} onChange={(next) => write(title, next)} />
    <TemplateField label="Text" ariaLabel={`Text of ${name}`} multiline value={text(item[body])} onChange={(next) => write(body, next)} />
    {file ? typeof item[media] === "string" || !(media in item) ? <ReferenceField label="Picture or file" value={text(item[media])} clearable onChange={pickFile} /> : <p className={styles.note}>Shows a file that was set as JSON. It is kept.</p> : null}
    {others.map((key) => <div className={styles.entry} key={key}><div className={styles.entryBody}><FreeValue label={words(key)} value={item[key]} onChange={(next) => onChange(withField(item, key, next))} /></div><IconButton label={`Remove ${words(key)} of ${name}`} onClick={() => onChange(withField(item, key, undefined))}><X size={16} aria-hidden="true" /></IconButton></div>)}
  </>;
}

function ShownList({ value, onChange, noun, file = false, max }: { value: unknown[]; onChange: (value: unknown[]) => void; noun: string; file?: boolean; max?: number }) {
  const update = (index: number, next: unknown) => onChange(value.map((entry, position) => position === index ? next : entry));
  return <div className={styles.entries}>{value.map((entry, index) => {
    const name = `${noun} ${index + 1}`;
    return <div className={styles.entry} key={index}><div className={styles.entryBody}>{value.length > 1 ? <strong className={styles.entryTitle}>{words(name)}</strong> : null}
      {typeof entry === "string" ? <TemplateField label={wholePath(entry) ? "Shows the result" : "Text"} ariaLabel={`Text of ${name}`} value={entry} onChange={(next) => update(index, next)} />
        : isObject(entry) ? <ShownItem item={entry} name={name} file={file} onChange={(next) => update(index, next)} /> : <JsonBox label={name} value={entry} onValue={(next) => update(index, next)} />}</div>
      <EntryButtons name={name} index={index} count={value.length} onMove={(offset) => onChange(moved(value, index, offset))} onRemove={() => onChange(value.filter((_, position) => position !== index))} /></div>;
  })}<Button variant="secondary" size="sm" icon={<Plus size={14} aria-hidden="true" />} disabled={max !== undefined && value.length >= max} onClick={() => onChange([...value, { label: "" }])}>Add {value.length ? "another" : "one"}<span className="sr-only"> {noun}</span></Button></div>;
}

function StepSelect({ label, value, steps, error, help, empty, onChange }: { label: string; value: string; steps: Stage[]; error?: string; help?: string; empty: string; onChange: (id: string | undefined) => void }) {
  const { stages } = useStageScope().definition;
  return <Field label={label} error={error} help={help}>{(control) => <Select {...control} value={value} onChange={(event) => onChange(event.target.value || undefined)}>
    <option value="">{empty}</option>
    {value && !steps.some((step) => step.id === value) ? <option value={value}>{value} (not possible here)</option> : null}
    {steps.map((step) => <option key={step.id} value={step.id}>Step {stages.indexOf(step) + 1}: {stageName(step, stages.indexOf(step))}</option>)}
  </Select>}</Field>;
}

export function ReviewForm({ stage, onChange }: FormProps) {
  const before = useStagesBefore();
  const mode: ShownMode = Array.isArray(stage.items_template) ? "own" : "list";
  const redo = stage.on_reject === "redo";
  const edit = asObject(stage.review_edit);
  const nothing = useProblem("items_template");
  const changeEdit = (key: string, value: unknown) => { const next = withField(edit, key, value); onChange(set(stage, "review_edit", Object.keys(next).length ? next : undefined)); };
  return <>
    <ShownMode label="What the person sees" mode={mode} options={["What I write here", "One entry for every item of a list"]} onChange={(next) => onChange(set(stage, "items_template", next === "own" ? [{ label: "" }] : ""))} />
    {mode === "own" && nothing ? <p className={styles.error} role="alert">{nothing}</p> : null}
    {mode === "own" ? <ShownList noun="entry" file value={stage.items_template as unknown[]} onChange={(next) => onChange(set(stage, "items_template", next))} />
      : <ReferenceField label="The list to show" required want="list" source="outside" help="The person says yes or no to every item." error={nothing} value={text(stage.items_template)} onChange={(next) => onChange(set(stage, "items_template", next))} />}
    <div className={styles.fields}>
      <Field label="After a no">{(control) => <Select {...control} value={redo ? "redo" : "end"} onChange={(event) => onChange(event.target.value === "redo" ? set(stage, "on_reject", "redo") : withoutFields(set(stage, "on_reject", "on_reject" in stage ? "end" : undefined), ["max_redo_rounds", "redo_stage"]) as Stage)}><option value="end">The line ends</option><option value="redo">Make it again, with the reason</option></Select>}</Field>
      {redo ? <><StepSelect label="Start again from" empty="The step that made it" value={text(stage.redo_stage)} steps={before} error={useProblem("redo_stage")} onChange={(next) => onChange(set(stage, "redo_stage", next))} />
        <NumberField label="How many times at most" whole min={1} max={5} placeholder="3" value={numberOf(stage.max_redo_rounds)} error={useProblem("max_redo_rounds")} onChange={(next) => onChange(set(stage, "max_redo_rounds", next))} /></> : null}
    </div>
    <details className={styles.more}><summary>Corrections by the person</summary><div className={styles.fields}>
      <Field label="The person may change the text">{(control) => <Select {...control} value={edit.editable === false ? "no" : edit.editable === true ? "yes" : ""} onChange={(event) => changeEdit("editable", event.target.value === "" ? undefined : event.target.value === "yes")}><option value="">As usual</option><option value="yes">Yes</option><option value="no">No</option></Select>}</Field>
      <StepSelect label="A wish goes to" help="This step gets what the person asks for, and runs again." empty="The step that made it" value={text(edit.source_stage)} steps={before} onChange={(next) => changeEdit("source_stage", next)} />
      <Field label="Ask where to publish after a yes" help="Only for steps after it that publish to two or more places.">{(control) => <Select {...control} value={stage.ask_platforms === false ? "no" : "yes"} onChange={(event) => onChange(set(stage, "ask_platforms", event.target.value === "no" ? false : undefined))}><option value="yes">Yes</option><option value="no">No, publish everywhere</option></Select>}</Field>
    </div></details>
  </>;
}

export function ChoiceForm({ stage, onChange }: FormProps) {
  const { definition, index } = useStageScope();
  const mode: ShownMode = Array.isArray(stage.options_template) ? "own" : "list";
  const again = asObject(stage.regenerate);
  const drop = asObject(stage.drop);
  const targets = rerunTargets(definition.stages, index, false);
  const keep = Array.isArray(drop.keep_fields) ? drop.keep_fields as string[] : [];
  const changeDrop = (key: string, value: unknown) => { const next = withField(drop, key, value); onChange(set(stage, "drop", Object.keys(next).length ? next : true)); };
  return <>
    <ShownMode label="The options" mode={mode} options={["What I write here", "From a list"]} onChange={(next) => onChange(set(stage, "options_template", next === "own" ? [{ label: "" }, { label: "" }] : ""))} />
    {mode === "own" ? <ShownList noun="option" max={8} value={stage.options_template as unknown[]} onChange={(next) => onChange(set(stage, "options_template", next))} />
      : <><ReferenceField label="The list with the options" required want="list" source="outside" error={useProblem("options_template")} value={text(stage.options_template)} onChange={(next) => onChange(set(stage, "options_template", next))} />
        <NumberField label="Show at most" whole min={1} max={8} placeholder="8" value={numberOf(stage.options_limit)} error={useProblem("options_limit")} onChange={(next) => onChange(set(stage, "options_limit", next))} /></>}
    <details className={styles.more}><summary>More buttons for the person</summary>
      <Checkbox label="“New options”: make other ones" checked={isObject(stage.regenerate)} disabled={!targets.length && !isObject(stage.regenerate)} onChange={(event) => onChange(set(stage, "regenerate", event.target.checked ? { rerun_from: targets[targets.length - 1]?.id ?? "" } : undefined))} />
      {!targets.length ? <p className={styles.note}>For this, an earlier step must make the options with a tool.</p> : null}
      {isObject(stage.regenerate) ? <div className={styles.fields}>
        <StepSelect label="Make them again from" empty="Choose…" value={text(again.rerun_from)} steps={targets} error={useProblem("regenerate")} onChange={(next) => onChange(set(stage, "regenerate", { ...again, rerun_from: next ?? "" }))} />
        <NumberField label="How many times at most" whole min={1} max={5} placeholder="3" value={numberOf(again.max)} onChange={(next) => onChange(set(stage, "regenerate", withField(again, "max", next)))} />
        <NameField label="Text on the button" placeholder="New options" value={text(again.label)} error={text(again.label).length > 40 ? "At most 40 letters." : undefined} onChange={(next) => onChange(set(stage, "regenerate", withField(again, "label", next || undefined)))} />
      </div> : null}
      <Checkbox label="“Drop”: take one option away" checked={Boolean(stage.drop)} onChange={(event) => onChange(set(stage, "drop", event.target.checked ? true : undefined))} />
      {stage.drop ? <div className={styles.fields}>
        <NameField label="Text on the Drop button" placeholder="Drop" value={text(drop.label)} error={text(drop.label).length > 40 ? "At most 40 letters." : undefined} onChange={(next) => changeDrop("label", next || undefined)} />
        <KeepFields value={keep} onChange={(next) => changeDrop("keep_fields", next.length ? next : undefined)} />
      </div> : null}
    </details>
  </>;
}
const readNames = (value: string[]) => [value.join(", ")];
const writeNames = ([line]: string[]) => line.split(",").map((name) => name.trim()).filter(Boolean).slice(0, 8);
function KeepFields({ value, onChange }: { value: string[]; onChange: (value: string[]) => void }) {
  const [[line], change] = useRows(value, readNames, writeNames, onChange);
  return <NameField label="Remember of a dropped option" placeholder="label" value={line} onChange={(next) => change([next])} />;
}

const POLL = ["poll_interval_seconds", "poll_interval_max_seconds", "max_wait_seconds"] as const;
/** Time, tries and repair: rarely needed, so they stay closed. */
export function MoreSettings({ stage, onChange, onIdChange }: FormProps & { onIdChange: (id: string) => void }) {
  const { definition, index } = useStageScope();
  const calls = ["operation", "stepped_operation", "async_operation"].includes(stage.kind);
  const tool = calls || stage.kind === "for_each";
  const gate = stage.kind.startsWith("gate:");
  const recovery = asObject(stage.on_content_failure);
  const targets = rerunTargets(definition.stages, index, true);
  const duration = (key: string, label: string, help?: string, usual?: number, placeholder?: string) => <DurationOf key={key} name={key} label={label} help={help} usual={usual} placeholder={placeholder} stage={stage} onChange={onChange} />;
  return <details className={styles.more}><summary>More settings</summary><div className={styles.fields}>
    <Field label="Step id" required help="Other steps read the result under this id. They are changed with it." error={useProblem("id")}>{(control) => <Input {...control} value={stage.id} spellCheck={false} autoCapitalize="none" onChange={(event) => onIdChange(event.target.value)} />}</Field>
    <NameField label="Note for others" value={text(stage.description)} placeholder="Optional" onChange={(next) => onChange(set(stage, "description", next || undefined))} />
    {tool ? <NumberField label="Seconds for one call" min={1} max={300} placeholder="30" value={numberOf(stage.timeout_seconds)} error={useProblem("timeout_seconds")} onChange={(next) => onChange(set(stage, "timeout_seconds", next))} /> : null}
    {calls ? <NumberField label="Try again after a failure" whole min={0} max={6} placeholder="As the server is set" value={numberOf(stage.auto_retry)} error={useProblem("auto_retry")} help="How many times, by itself." onChange={(next) => onChange(set(stage, "auto_retry", next))} /> : null}
    {tool ? [duration(POLL[2], "Wait for the job at most", "For work that takes longer than one call.", 3600), duration(POLL[0], "Look every", undefined, 1), duration(POLL[1], "Later, look every", "The time between two looks grows up to this.", 1)] : null}
    {gate ? [duration("remind_after_seconds", "Remind after", undefined, 3600, "Never"), duration("expires_after_seconds", "Give up after", "Then the question closes.", 86400, "Never")] : null}
    {calls ? <div className={styles.wide}><Checkbox label="Use the earlier result again when nothing has changed" checked={stage.reuse_unchanged === true} onChange={(event) => onChange(set(stage, "reuse_unchanged", event.target.checked ? true : "reuse_unchanged" in stage ? false : undefined))} /></div> : null}
    {!gate && (targets.length || isObject(stage.on_content_failure)) ? <fieldset className={styles.group}><legend>When the result is wrong</legend>
      <Checkbox label="Repair it by itself: run steps again with a note" checked={isObject(stage.on_content_failure)} onChange={(event) => onChange(set(stage, "on_content_failure", event.target.checked ? { rerun_from: targets[targets.length - 1]?.id ?? "", max: 1, note: "" } : undefined))} />
      {isObject(stage.on_content_failure) ? <div className={styles.fields}>
        <StepSelect label="Run again from" empty="Choose…" value={text(recovery.rerun_from)} steps={targets} error={useProblem("on_content_failure")} onChange={(next) => onChange(set(stage, "on_content_failure", { ...recovery, rerun_from: next ?? "" }))} />
        <Field label="How many times">{(control) => <Select {...control} value={String(recovery.max ?? 1)} onChange={(event) => onChange(set(stage, "on_content_failure", { ...recovery, max: Number(event.target.value) }))}><option value="1">Once</option><option value="2">Twice</option></Select>}</Field>
        <NameField label="Note for the steps that run again" placeholder="For example: Keep it shorter." value={text(recovery.note)} onChange={(next) => onChange(set(stage, "on_content_failure", { ...recovery, note: next }))} />
      </div> : null}
    </fieldset> : null}
  </div></details>;
}
function DurationOf({ name, label, help, usual, placeholder, stage, onChange }: FormProps & { name: string; label: string; help?: string; usual?: number; placeholder?: string }) {
  return <DurationField label={label} help={help} usual={usual} placeholder={placeholder} value={numberOf(stage[name])} error={useProblem(name)} onChange={(next) => onChange(set(stage, name, next))} />;
}

/** Fields that no form shows, in the words of the definition. They are never changed. */
export function KeptFields({ stage }: { stage: Stage }) {
  const shown = new Set(["id", "kind", "label", "title", "description", "on_content_failure", "contract", "operation", "operation_id", "operation_name", "operation_kind", "args_template", "status_operation", "status_args_template", "status_ref_field", "async_ref_path",
    "timeout_seconds", "auto_retry", "reuse_unchanged", ...POLL, "items", "input", "concurrency", "max_items", "on_item_error", "fields", "where", "sort", "limit", "options_template", "options_limit", "regenerate", "drop", "remind_after_seconds", "expires_after_seconds",
    "items_template", "item_review", "review_edit", "on_reject", "max_redo_rounds", "redo_stage", "ask_platforms", "when", "message_template"]);
  const kept = Object.keys(stage).filter((key) => !shown.has(key));
  return kept.length ? <p className={styles.note}><Badge>Kept</Badge> This step also has {kept.map(words).join(", ")}. It stays as it is; experts see it in the JSON below.</p> : null;
}
