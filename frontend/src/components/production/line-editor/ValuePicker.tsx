import { useEffect, useMemo, useRef, useState } from "react";
import { Plus } from "lucide-react";
import { Badge } from "../../ui/DataDisplay";
import { Button } from "../../ui/Button";
import { Dialog } from "../../ui/Feedback";
import { Checkbox, FormField, Input, Textarea } from "../../ui/FormControls";
import { hasTemplate, plainPath, short, template, templatePaths, wholePath } from "./model";
import { Field, useStageScope } from "./scope";
import { describePath, typeWord, valueGroups, type ValueOption, type ValueType } from "./values";
import styles from "./LineEditor.module.css";

function sampleText(value: unknown): string {
  if (value === undefined || value === null || value === "") return "";
  if (Array.isArray(value)) return `${value.length} ${value.length === 1 ? "entry" : "entries"}`;
  return typeof value === "object" ? "" : short(String(value), 70);
}

/** `outside`: not the item of the list; `item`: only that. */
export type ValueSource = "any" | "outside" | "item";

/** Choose a value instead of typing its path: start values, results of earlier steps, the item of a list. */
export function ValuePicker({ title, want = "any", source = "any", onPick, onClose }: { title: string; want?: "any" | "list"; source?: ValueSource; onPick: (path: string, option?: ValueOption) => void; onClose: () => void }) {
  const scope = useStageScope();
  const [search, setSearch] = useState("");
  const [all, setAll] = useState(false);
  const [other, setOther] = useState<Record<string, string>>({});
  const groups = useMemo(() => valueGroups({ ...scope, item: source === "outside" ? undefined : scope.item }).filter((group) => source !== "item" || group.key === "item"), [scope, source]);
  const wanted = search.trim().toLowerCase();
  const fits = (option: ValueOption) => (want === "any" || all || option.type === "list" || option.type === "unknown") && (!wanted || `${option.label} ${sampleText(option.sample)}`.toLowerCase().includes(wanted));
  const ownPath = (key: string, base: string) => {
    const name = (other[key] ?? "").trim().replace(/\s*[.›]\s*/g, ".");
    return /^[a-zA-Z0-9_-]+(\.[a-zA-Z0-9_-]+)*$/.test(name) ? `${base}.${name}` : "";
  };
  return <Dialog open title={title} description={want === "list" ? "Choose the list." : "Choose where the value comes from."} labelledBy="value-picker-title" onClose={onClose}>
    <div className={styles.picker}>
      <FormField label="Search" htmlFor="value-picker-search"><Input id="value-picker-search" type="search" value={search} onChange={(event) => setSearch(event.target.value)} placeholder="Name of a value" /></FormField>
      {want === "list" ? <Checkbox label="Also show values that are not lists" checked={all} onChange={(event) => setAll(event.target.checked)} /> : null}
      {groups.map((group) => {
        const options = group.options.filter(fits);
        const base = group.key === "vars" ? "run.vars" : group.base;
        if (wanted && !options.length) return null;
        const path = base ? ownPath(group.key, base) : "";
        const pickOwn = () => { if (!path) return; if (group.key === "vars") scope.addName(path.split(".")[2]); onPick(path); };
        return <section key={group.key} className={styles.pickerGroup} aria-label={group.title}>
          <h3>{group.title}</h3>
          {group.about ? <p>{group.about}</p> : null}
          {options.length ? <ul>{options.map((option) => <li key={option.path}><Button variant="ghost" className={styles.pickerOption} onClick={() => onPick(option.path, option)}>
            <strong>{option.label}</strong>{typeWord(option.type) ? <Badge>{typeWord(option.type)}</Badge> : null}{sampleText(option.sample) ? <small>{sampleText(option.sample)}</small> : null}
          </Button></li>)}</ul> : group.options.length || group.key === "vars" ? null : <p>This tool does not say what its answer contains. Start the line once, and its values appear here. Or write the name of a field.</p>}
          {base && !wanted ? <div className={styles.pair}><Input aria-label={group.key === "vars" ? "Name of a new start value" : `Name of another field in ${group.title}`} value={other[group.key] ?? ""} placeholder={group.key === "vars" ? "New start value, for example topic" : "Another field, for example title"}
            onChange={(event) => setOther((current) => ({ ...current, [group.key]: event.target.value }))} onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); pickOwn(); } }} />
            <Button variant="secondary" disabled={!path} onClick={pickOwn}>{group.key === "vars" ? "Add" : "Use"}<span className="sr-only"> {group.key === "vars" ? "this start value" : `this field of ${group.title}`}</span></Button></div> : null}
        </section>;
      })}
    </div>
  </Dialog>;
}

/** Says in words which values a text contains. */
export function UsedValues({ value }: { value: unknown }) {
  const { definition } = useStageScope();
  const paths = [...new Set(templatePaths(value).map(plainPath))];
  return paths.length ? <p className={styles.used}>Uses {paths.map((path) => describePath(path, definition.stages)).join("; ")}.</p> : null;
}

/** Free text in which values can be inserted at the cursor. */
export function TemplateField({ label, value, onChange, multiline = false, rows = 3, help, error, required, placeholder, ariaLabel, className }: {
  label: string; value: string; onChange: (value: string) => void; multiline?: boolean; rows?: number; help?: string; error?: string; required?: boolean; placeholder?: string; ariaLabel?: string; className?: string;
}) {
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLInputElement & HTMLTextAreaElement>(null);
  const cursor = useRef<number | null>(null);
  // The cursor belongs behind the inserted value, once the box shows it.
  useEffect(() => {
    if (cursor.current === null || open) return;
    const place = cursor.current;
    cursor.current = null;
    box.current?.focus();
    box.current?.setSelectionRange(place, place);
  });
  const insert = (path: string) => {
    const start = box.current?.selectionStart ?? value.length;
    const end = box.current?.selectionEnd ?? start;
    const added = template(path);
    cursor.current = start + added.length;
    setOpen(false);
    onChange(value.slice(0, start) + added + value.slice(end));
  };
  const Control = multiline ? Textarea : Input;
  return <div className={`${styles.template} ${className ?? ""}`.trim()}>
    <Field label={label} help={help} error={error} required={required}>{(control) =>
      <Control {...control} aria-label={ariaLabel} ref={box} {...(multiline ? { rows } : {})} value={value} placeholder={placeholder} onChange={(event: { target: { value: string } }) => onChange(event.target.value)} />}</Field>
    <Button variant="ghost" size="sm" icon={<Plus size={14} aria-hidden="true" />} onClick={() => setOpen(true)}>Insert a value<span className="sr-only"> into {label}</span></Button>
    {hasTemplate(value) ? <UsedValues value={value} /> : null}
    {open ? <ValuePicker title={`Insert a value into “${label}”`} onPick={insert} onClose={() => setOpen(false)} /> : null}
  </div>;
}

/** One whole value that comes from somewhere else. `braces` is off for a condition, whose path stands alone. */
export function ReferenceField({ label, value, onChange, want = "any", source = "any", help, error, required, braces = true, clearable = false }: {
  label: string; value: string; onChange: (value: string, type?: ValueType) => void; want?: "any" | "list"; source?: ValueSource; help?: string; error?: string; required?: boolean; braces?: boolean; clearable?: boolean;
}) {
  const { definition } = useStageScope();
  const [open, setOpen] = useState(false);
  const path = braces ? wholePath(value) : value;
  const shown = path ? describePath(path, definition.stages) : value;
  return <Field label={label} help={help} error={error} required={required}>{(control) => <div className={styles.reference} data-empty={!value || undefined}>
    <Button id={control.id} aria-describedby={control["aria-describedby"]} variant="secondary" className={styles.referenceButton} aria-label={`${label}: ${shown || "choose"}`} onClick={() => setOpen(true)}>{shown || "Choose…"}</Button>
    {clearable && value ? <Button variant="ghost" size="sm" onClick={() => onChange("")}>Remove<span className="sr-only"> {label}</span></Button> : null}
    {open ? <ValuePicker title={label} want={want} source={source} onPick={(next, option) => { setOpen(false); onChange(braces ? template(next) : next, option?.type); }} onClose={() => setOpen(false)} /> : null}
  </div>}</Field>;
}
