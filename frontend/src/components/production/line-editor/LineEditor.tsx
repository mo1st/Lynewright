// The line builder. The draft definition is the only source: every form changes its own field of it
// and leaves the rest alone, so what others wrote into a definition is never lost.
import { useEffect, useMemo, useRef, useState } from "react";
import { Plus } from "lucide-react";
import type { ProductionOperation } from "../../../api/productionLinesClient";
import { Button } from "../../ui/Button";
import { Banner, Dialog } from "../../ui/Feedback";
import { Checkbox, Input } from "../../ui/FormControls";
import { AdvancedDefinition } from "./AdvancedDefinition";
import { findProblems, serverProblem, type Problem } from "./checks";
import { freeId, newStage, renameStage, slug, STAGE_ID, STEP_KINDS, text, withField, type Definition, type Draft, type Stage } from "./model";
import { LineSettings } from "./LineSettings";
import { Field, StageScopeProvider } from "./scope";
import { KindIcon, StageCard } from "./StageCard";
import { StartValues } from "./StartValues";
import { NO_SAMPLES, withQuestion, type Samples } from "./values";
import styles from "./LineEditor.module.css";

export type LineEditorProps = {
  draft: Draft;
  isNew: boolean;
  operations: ProductionOperation[];
  toolsLoading?: boolean;
  /** What the last run of this line had, for the choice of values and the previews. */
  samples?: Samples;
  busy: boolean;
  /** The answer of the server to the last try to save. */
  serverError?: string;
  onDraftChange: (draft: Draft) => void;
  onSave: () => void;
  onClose: () => void;
};

/** Bring the first problem into view and put the cursor into its box. */
function focusProblem(root: HTMLElement | null): void {
  const alert = root?.querySelector<HTMLElement>("[role='alert']");
  if (!alert) return;
  for (let parent = alert.parentElement; parent && parent !== root; parent = parent.parentElement) if (parent instanceof HTMLDetailsElement) parent.open = true;
  const target = alert.parentElement?.querySelector<HTMLElement>("input, select, textarea, button");
  (target ?? alert).focus();
  alert.scrollIntoView?.({ block: "center" });
}

export default function LineEditor({ draft, isNew, operations, toolsLoading = false, samples = NO_SAMPLES, busy, serverError = "", onDraftChange, onSave, onClose }: LineEditorProps) {
  const { definition } = draft;
  const { stages } = definition;
  const root = useRef<HTMLElement>(null);
  // Each step has a key of its own that moves with it, so that a box keeps its cursor and its text.
  const keys = useRef<number[]>([]);
  const nextKey = useRef(0);
  while (keys.current.length < stages.length) keys.current.push(nextKey.current++);
  if (keys.current.length > stages.length) keys.current.length = stages.length;
  const [openKeys, setOpenKeys] = useState<Set<number>>(() => new Set(stages.length <= 3 ? keys.current : []));
  // Ids of steps that were added here follow their name until a person writes an id.
  const followsName = useRef(new Set<number>());
  const lineIdFollows = useRef(isNew && !draft.id);
  // The last id that other steps could name. References follow only when the new one works.
  const goodIds = useRef(new Map<number, string>());
  stages.forEach((stage, index) => {
    if (STAGE_ID.test(stage.id) && !stages.some((other, position) => position !== index && other.id === stage.id)) goodIds.current.set(keys.current[index], stage.id);
  });
  const [extraNames, setExtraNames] = useState<string[]>([]);
  const [adding, setAdding] = useState<number | null>(null);
  const [removed, setRemoved] = useState<{ stage: Stage; index: number } | null>(null);
  const [tried, setTried] = useState(false);
  const [focusWanted, setFocusWanted] = useState(0);
  const [refused, setRefused] = useState<{ message: string; definition: Definition } | null>(null);
  const latest = useRef(definition);
  latest.current = definition;

  useEffect(() => { setRefused(serverError ? { message: serverError, definition: latest.current } : null); }, [serverError]);
  const found = useMemo(() => findProblems(draft, operations), [draft, operations]);
  // The answer of the server is about the line as it was sent.
  const answer = refused && refused.definition === definition ? serverProblem(refused.message, stages) : null;
  const problems: Problem[] = [...(answer ? [answer] : []), ...found.filter((problem) => problem.kind === "wrong" || tried)];
  const answerStep = answer?.stage ?? -1;
  useEffect(() => {
    if (answerStep < 0) return;
    setOpenKeys((current) => new Set([...current, keys.current[answerStep]]));
    setFocusWanted((count) => count + 1);
  }, [answerStep, refused]);
  useEffect(() => { if (focusWanted) focusProblem(root.current); }, [focusWanted]);

  const write = (next: Definition) => onDraftChange({ ...draft, definition: next });
  const writeStages = (next: Stage[]) => write({ ...definition, stages: next });
  const changeStage = (index: number, stage: Stage) => writeStages(stages.map((item, position) => position === index ? stage : item));
  const withId = (base: Definition, index: number, id: string): Definition => {
    const from = goodIds.current.get(keys.current[index]);
    const works = STAGE_ID.test(id) && !base.stages.some((stage, position) => position !== index && stage.id === id);
    if (works && from !== undefined) return renameStage(base, index, from, id);
    return { ...base, stages: base.stages.map((stage, position) => position === index ? { ...stage, id } : stage) };
  };
  const changeName = (index: number, name: string) => {
    const named = { ...definition, stages: stages.map((stage, position) => position === index ? withField(stage, "label", name || undefined) as Stage : stage) };
    const wanted = slug(name);
    write(followsName.current.has(keys.current[index]) && wanted ? withId(named, index, freeId(wanted, stages, index)) : named);
  };
  const changeId = (index: number, id: string) => { followsName.current.delete(keys.current[index]); write(withId(definition, index, id)); };
  const insert = (stage: Stage, index: number) => {
    const key = nextKey.current++;
    keys.current.splice(index, 0, key);
    setOpenKeys((current) => new Set([...current, key]));
    writeStages([...stages.slice(0, index), stage, ...stages.slice(index)]);
    return key;
  };
  const add = (kind: string) => {
    const index = adding ?? stages.length;
    followsName.current.add(insert(withQuestion(newStage(kind, freeId(`step-${stages.length + 1}`, stages)), stages.slice(0, index), operations), index));
    setAdding(null);
    window.setTimeout(() => root.current?.querySelector<HTMLElement>(`[data-step="${index + 1}"] input`)?.focus(), 0);
  };
  const move = (index: number, offset: number) => {
    const target = index + offset;
    if (target < 0 || target >= stages.length) return;
    [keys.current[index], keys.current[target]] = [keys.current[target], keys.current[index]];
    const next = [...stages];
    [next[index], next[target]] = [next[target], next[index]];
    writeStages(next);
  };
  const copy = (index: number) => {
    const source = structuredClone(stages[index]);
    const id = freeId(`${source.id || "step"}-copy`, stages);
    const label = text(source.label);
    insert(renameStage({ stages: [label ? { ...source, label: `${label} (copy)` } : source] }, 0, source.id, id).stages[0], index + 1);
  };
  const remove = (index: number) => {
    setRemoved({ stage: stages[index], index });
    keys.current.splice(index, 1);
    writeStages(stages.filter((_, position) => position !== index));
  };
  const undo = () => { if (removed) insert(removed.stage, Math.min(removed.index, stages.length)); setRemoved(null); };
  const save = () => {
    if (!found.length) return onSave();
    setTried(true);
    setOpenKeys((current) => new Set([...current, ...found.filter((problem) => problem.stage >= 0).map((problem) => keys.current[problem.stage])]));
    setFocusWanted((count) => count + 1);
  };
  const lineError = (field: string) => problems.find((problem) => problem.stage < 0 && problem.field === field)?.message;
  const everyOpen = keys.current.every((key) => openKeys.has(key));

  return <section ref={root} className={styles.editor} aria-label="Line builder">
    <div className={styles.block}>
      <div className={styles.head}><p className="ui-eyebrow">Line builder</p><Button variant="ghost" onClick={onClose}>Close</Button></div>
      <div className={styles.fields}>
        <Field label="Name" required error={lineError("name")}>{(control) => <Input {...control} value={draft.name} placeholder="For example Weekly report" onChange={(event) => onDraftChange({ ...draft, name: event.target.value, ...(lineIdFollows.current ? { id: slug(event.target.value) } : {}) })} />}</Field>
        <Field label="Line id" required help={isNew ? "A short name for addresses and rules. It cannot be changed later." : "The id of a saved line stays as it is."} error={lineError("line-id")}>{(control) => <Input {...control} value={draft.id} disabled={!isNew} spellCheck={false} autoCapitalize="none" placeholder="weekly-report" onChange={(event) => { lineIdFollows.current = false; onDraftChange({ ...draft, id: event.target.value }); }} />}</Field>
        <Checkbox label="Switched on" checked={draft.enabled} onChange={(event) => onDraftChange({ ...draft, enabled: event.target.checked })} />
      </div>
    </div>
    <StartValues definition={definition} samples={samples} extraNames={extraNames} onNames={setExtraNames} onChange={write} />
    <div className={styles.block}>
      <div className={styles.head}><div><h3>Steps</h3><p className={styles.note}>They run one after another, from top to bottom.</p></div>
        {stages.length > 1 ? <Button variant="ghost" onClick={() => setOpenKeys(everyOpen ? new Set() : new Set(keys.current))}>{everyOpen ? "Close all steps" : "Open all steps"}</Button> : null}</div>
      {lineError("stages") ? <p className={styles.error} role="alert">{lineError("stages")}</p> : null}
      {stages.length ? <ol className={styles.steps}>{stages.map((_, index) => {
        const key = keys.current[index];
        const scope = { definition, index, operations, toolsLoading, samples, problems: problems.filter((problem) => problem.stage === index), extraNames, addName: (name: string) => setExtraNames((current) => current.includes(name) ? current : [...current, name]) };
        return <li key={key}><StageScopeProvider value={scope}><StageCard open={openKeys.has(key)} last={index === stages.length - 1}
          onToggle={() => setOpenKeys((current) => { const next = new Set(current); if (!next.delete(key)) next.add(key); return next; })}
          onChange={(stage) => changeStage(index, stage)} onName={(name) => changeName(index, name)} onIdChange={(id) => changeId(index, id)}
          onMove={(offset) => move(index, offset)} onCopy={() => copy(index)} onRemove={() => remove(index)} onAddAfter={() => setAdding(index + 1)} /></StageScopeProvider></li>;
      })}</ol> : <p className={styles.note}>No step yet. Add the first one, for example “Call a tool”.</p>}
      {removed ? <p className={styles.row} role="status">The step was removed. <Button variant="ghost" size="sm" onClick={undo}>Undo</Button></p> : null}
      <div><Button variant="secondary" icon={<Plus size={16} aria-hidden="true" />} onClick={() => setAdding(stages.length)}>Add a step</Button></div>
    </div>
    <LineSettings definition={definition} onChange={write} />
    <AdvancedDefinition draft={draft} onChange={onDraftChange} />
    {refused && refused.definition === definition && !answer ? <Banner tone="danger" title="The line was not saved">{refused.message}</Banner> : null}
    {tried && found.length ? <Banner tone="warning" title={found.length === 1 ? "One thing is missing or wrong" : `${found.length} things are missing or wrong`}>They are marked above. <Button variant="ghost" size="sm" onClick={() => setFocusWanted((count) => count + 1)}>Show the first one</Button> <Button variant="ghost" size="sm" onClick={onSave}>Save anyway</Button></Banner> : null}
    <div className={styles.row}><Button onClick={save} busy={busy}>Save line</Button><Button variant="secondary" onClick={onClose}>Cancel</Button></div>
    {adding !== null ? <Dialog open title="Add a step" description="What should happen next?" labelledBy="add-step-title" onClose={() => setAdding(null)}>
      <ul className={styles.kinds}>{STEP_KINDS.map((item) => <li key={item.kind}><Button variant="ghost" className={styles.kindChoice} icon={<KindIcon kind={item.kind} />} onClick={() => add(item.kind)}><strong>{item.name}</strong><span>{item.about}</span><small>{item.kind}</small></Button></li>)}</ul>
    </Dialog> : null}
  </section>;
}
