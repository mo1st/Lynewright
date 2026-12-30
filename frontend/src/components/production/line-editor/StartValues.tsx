// A line does not store a list of its start values: they are what its steps read. This form shows
// them, renames them everywhere, and says which must be given.
import { useState } from "react";
import { Plus } from "lucide-react";
import { Badge } from "../../ui/DataDisplay";
import { Button } from "../../ui/Button";
import { Checkbox, Input } from "../../ui/FormControls";
import { NameField } from "./boxes";
import { plainPath, rewritePaths, short, type Definition } from "./model";
import { Field } from "./scope";
import { schemaType, startValues, typeWord, type Samples } from "./values";
import styles from "./LineEditor.module.css";

const NAME = /^[a-zA-Z0-9_-]+$/;
const belongsTo = (path: string, name: string) => plainPath(path) === `run.vars.${name}` || plainPath(path).startsWith(`run.vars.${name}.`);

export function StartValues({ definition, samples, extraNames, onNames, onChange }: { definition: Definition; samples: Samples; extraNames: string[]; onNames: (names: string[]) => void; onChange: (definition: Definition) => void }) {
  const [added, setAdded] = useState("");
  const [renaming, setRenaming] = useState<{ from: string; to: string } | null>(null);
  const values = startValues(definition);
  const unused = extraNames.filter((name) => !values.some((value) => value.name === name));
  const taken = [...values.map((value) => value.name), ...unused];
  const name = added.trim();
  const problem = name && !NAME.test(name) ? "Use letters, digits, - and _ only." : taken.includes(name) ? "This name is there already." : undefined;
  const add = () => { if (!name || problem) return; onNames([...extraNames, name]); setAdded(""); };
  const setNeeded = (target: string, needed: boolean) => onChange({ ...definition, stages: rewritePaths(definition.stages, (path) => belongsTo(path, target) ? needed ? plainPath(path) : `${plainPath(path)}?` : path) });
  const renameProblem = renaming && (!NAME.test(renaming.to) ? "Use letters, digits, - and _ only." : renaming.to !== renaming.from && taken.includes(renaming.to) ? "This name is there already." : undefined);
  const rename = () => {
    if (!renaming || renameProblem) return;
    const { from, to } = renaming;
    onChange({ ...definition, stages: rewritePaths(definition.stages, (path) => belongsTo(path, from) ? `run.vars.${to}${path.slice(`run.vars.${from}`.length)}` : path) });
    onNames(extraNames.map((item) => item === from ? to : item));
    setRenaming(null);
  };
  return <section className={styles.block} aria-labelledby="start-values-title">
    <div><h3 id="start-values-title">Start values</h3><p className={styles.note}>What a person or a rule gives when the line starts, for example a topic or an address.</p></div>
    {values.length || unused.length ? <ul className={styles.values}>{values.map((value) => {
      const last = samples.vars[value.name];
      const type = typeWord(schemaType(undefined, last));
      return <li key={value.name}>
        {renaming?.from === value.name ? <form className={styles.pair} onSubmit={(event) => { event.preventDefault(); event.stopPropagation(); rename(); }}><NameField label="New name" value={renaming.to} error={renameProblem || undefined} onChange={(to) => setRenaming({ from: value.name, to })} /><Button size="sm" type="submit" disabled={Boolean(renameProblem)}>Rename</Button><Button size="sm" variant="ghost" onClick={() => setRenaming(null)}>Cancel</Button></form> : <>
          <strong>{value.name}</strong>{type ? <Badge>{type}</Badge> : null}
          {value.required ? <Checkbox label={<>Must be given<span className="sr-only">: {value.name}</span></>} checked={value.needed} onChange={(event) => setNeeded(value.name, event.target.checked)} /> : null}
          <Button size="sm" variant="ghost" onClick={() => setRenaming({ from: value.name, to: value.name })}>Rename<span className="sr-only"> {value.name}</span></Button>
          <small>Used in {value.steps.length === 1 ? "step" : "steps"} {value.steps.map((step) => step + 1).join(", ")}{last !== undefined && typeof last !== "object" ? `. Last time: ${short(String(last), 40)}` : ""}</small></>}
      </li>;
    })}{unused.map((item) => <li key={item}><strong>{item}</strong><small>Not used yet. Insert it in a step.</small><Button size="sm" variant="ghost" onClick={() => onNames(extraNames.filter((other) => other !== item))}>Remove<span className="sr-only"> {item}</span></Button></li>)}</ul> : <p className={styles.note}>None yet.</p>}
    <Field label="Add a start value" error={problem}>{(control) => <div className={styles.pair}><Input {...control} value={added} placeholder="For example topic" onChange={(event) => setAdded(event.target.value)} onKeyDown={(event) => { if (event.key === "Enter") { event.preventDefault(); add(); } }} /><Button variant="secondary" icon={<Plus size={14} aria-hidden="true" />} disabled={!name || Boolean(problem)} onClick={add}>Add<span className="sr-only"> the start value</span></Button></div>}</Field>
  </section>;
}
