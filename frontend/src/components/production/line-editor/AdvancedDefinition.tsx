import { useEffect, useRef, useState } from "react";
import { Textarea } from "../../ui/FormControls";
import type { Draft } from "./model";
import { Field } from "./scope";
import styles from "./LineEditor.module.css";

/** The whole definition as JSON. It and the forms change the same draft, so they always agree. */
export function AdvancedDefinition({ draft, onChange }: { draft: Draft; onChange: (next: Draft) => void }) {
  const [text, setText] = useState(() => JSON.stringify(draft.definition, null, 2));
  const [error, setError] = useState("");
  // What was typed here comes back as the draft. Writing it out again would move the cursor.
  const typed = useRef(draft.definition);
  useEffect(() => {
    if (typed.current === draft.definition) return;
    typed.current = draft.definition;
    setText(JSON.stringify(draft.definition, null, 2));
    setError("");
  }, [draft.definition]);
  return <details className={styles.more}>
    <summary>For experts: the line as JSON</summary>
    <Field label="Definition JSON" help="You never need this. It shows the same line as the forms above, and both follow each other." error={error || undefined}>{(control) => <Textarea {...control} className={styles.json} rows={14} spellCheck={false} value={text} onChange={(event) => {
      setText(event.target.value);
      try {
        const parsed = JSON.parse(event.target.value);
        if (!parsed || typeof parsed !== "object" || !Array.isArray(parsed.stages) || parsed.stages.some((stage: unknown) => !stage || typeof stage !== "object" || Array.isArray(stage))) throw new Error("The definition needs a list “stages”, and every stage must be an object.");
        // The forms need both on every step.
        parsed.stages = parsed.stages.map((stage: Record<string, unknown>) => typeof stage.id === "string" && typeof stage.kind === "string" ? stage : { id: "", kind: "operation", ...stage });
        setError("");
        typed.current = parsed;
        onChange({ ...draft, definition: parsed });
      } catch (caught) {
        setError(caught instanceof SyntaxError ? "This is not complete JSON yet. The last complete version is kept." : caught instanceof Error ? caught.message : "This is not complete JSON yet.");
      }
    }} />}</Field>
  </details>;
}
