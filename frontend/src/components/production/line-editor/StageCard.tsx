import { useRef, useState } from "react";
import { ArrowDown, ArrowUp, Bell, ChevronDown, CircleHelp, Copy, Filter, Hourglass, ListChecks, Repeat, Split, Trash2, Wrench } from "lucide-react";
import { Badge } from "../../ui/DataDisplay";
import { Button, IconButton } from "../../ui/Button";
import { Input, Select } from "../../ui/FormControls";
import { explainStage } from "./sentences";
import { callsTool, changedKind, STEP_KINDS, stageName, text, withField, type Json, type Stage } from "./model";
import { Field, useStageScope } from "./scope";
import { ChoiceForm, ConditionForm, ForEachForm, KeptFields, MapForm, MessageForm, MoreSettings, ReviewForm, ToolForm } from "./StageForms";
import { unknownItemFields, withQuestion } from "./values";
import styles from "./LineEditor.module.css";

const ICONS: Record<string, typeof Wrench> = { operation: Wrench, stepped_operation: ListChecks, async_operation: Hourglass, for_each: Repeat, map: Filter, condition: Split, "gate:review": CircleHelp, "gate:choice": ListChecks, notify: Bell };
export function KindIcon({ kind }: { kind: string }) {
  const Icon = ICONS[kind] ?? Wrench;
  return <span className={styles.kindIcon} aria-hidden="true"><Icon size={18} /></span>;
}

export type StageCardProps = {
  open: boolean;
  last: boolean;
  onToggle: () => void;
  onChange: (stage: Stage) => void;
  onName: (name: string) => void;
  onIdChange: (id: string) => void;
  onMove: (offset: number) => void;
  onCopy: () => void;
  onRemove: () => void;
  onAddAfter: () => void;
};

export function StageCard({ open, last, onToggle, onChange, onName, onIdChange, onMove, onCopy, onRemove, onAddAfter }: StageCardProps) {
  const { definition, index, operations, problems } = useStageScope();
  const stage = definition.stages[index];
  const number = index + 1;
  // What was filled in for another kind comes back when a person changes the kind again.
  const remembered = useRef(new Map<string, Stage>());
  const [body] = useState(() => `step-${Math.random().toString(36).slice(2)}`);
  const changeKind = (kind: string) => {
    remembered.current.set(stage.kind, stage);
    const earlier = remembered.current.get(kind);
    if (!earlier) return onChange(withQuestion(changedKind(stage, kind), definition.stages.slice(0, index), operations));
    let next: Stage = { ...earlier, id: stage.id };
    for (const key of ["label", "description"]) next = withField(next as Json, key, stage[key]) as Stage;
    onChange(next);
  };
  const known = STEP_KINDS.some((item) => item.kind === stage.kind);
  const general = problems.filter((problem) => problem.field === "values");
  const warnings = unknownItemFields(stage, definition.stages.slice(0, index), operations);
  const form = { stage, onChange };
  return <article className={styles.card} data-step={number} aria-label={`Step ${number}: ${stageName(stage, index)}`}>
    <header className={styles.cardHead}>
      <KindIcon kind={stage.kind} />
      <div className={styles.cardTitle}>
        <h4><Button variant="ghost" className={styles.toggle} aria-expanded={open} aria-controls={body} onClick={onToggle}>{number}. {stageName(stage, index)}<ChevronDown size={16} aria-hidden="true" /></Button></h4>
        <p>{explainStage(stage, index, definition.stages, operations)}</p>
        {problems.length ? <Badge tone="danger">{problems.length === 1 ? "1 thing to fix" : `${problems.length} things to fix`}</Badge> : null}
      </div>
      <div className={styles.cardActions}>
        <IconButton label={`Move step ${number} up`} disabled={index === 0} onClick={() => onMove(-1)}><ArrowUp size={16} aria-hidden="true" /></IconButton>
        <IconButton label={`Move step ${number} down`} disabled={last} onClick={() => onMove(1)}><ArrowDown size={16} aria-hidden="true" /></IconButton>
        <IconButton label={`Copy step ${number}`} onClick={onCopy}><Copy size={16} aria-hidden="true" /></IconButton>
        <IconButton label={`Remove step ${number}`} onClick={onRemove}><Trash2 size={16} aria-hidden="true" /></IconButton>
      </div>
    </header>
    {/* A closed step stays in the page, so that a half written number or name is not lost. */}
    <div id={body} className={styles.cardBody} hidden={!open}>
      {general.map((problem) => <p className={styles.error} role="alert" key={problem.message}>{problem.message}</p>)}
      <div className={styles.fields}>
        <Field label="Step name">{(control) => <Input {...control} value={text(stage.label)} placeholder={stageName(stage, index)} onChange={(event) => onName(event.target.value)} />}</Field>
        <Field label="What it does" help={stage.kind}>{(control) => <Select {...control} value={stage.kind} onChange={(event) => changeKind(event.target.value)}>{known ? null : <option value={stage.kind}>{stage.kind}</option>}{STEP_KINDS.map((item) => <option key={item.kind} value={item.kind}>{item.name}</option>)}</Select>}</Field>
      </div>
      {stage.kind === "for_each" ? <ForEachForm {...form} /> : callsTool(stage.kind) ? <ToolForm {...form} />
        : stage.kind === "map" ? <MapForm {...form} /> : stage.kind === "condition" ? <ConditionForm {...form} /> : stage.kind === "notify" ? <MessageForm {...form} />
          : stage.kind === "gate:review" ? <ReviewForm {...form} /> : stage.kind === "gate:choice" ? <ChoiceForm {...form} /> : <p className={styles.note}>This kind of step is not known here. It is kept as it is.</p>}
      {warnings.map(({ field, input }) => <p className={styles.note} role="status" key={input}><Badge tone="attention">Schema warning</Badge> Source output does not declare item field “{field}” used by input “{input}”.</p>)}
      <MoreSettings {...form} onIdChange={onIdChange} />
      <KeptFields stage={stage} />
      <div><Button variant="ghost" size="sm" onClick={onAddAfter}>Add a step after this one</Button></div>
    </div>
  </article>;
}

