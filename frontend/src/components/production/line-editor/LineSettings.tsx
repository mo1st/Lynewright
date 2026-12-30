import type { ProductionLine } from "../../../api/productionLinesClient";
import { Checkbox, Select } from "../../ui/FormControls";
import { asObject, isObject, isOperation, stageName, withField, type Definition, type Json } from "./model";
import { SchemaFields } from "./SchemaFields";
import { Field } from "./scope";
import styles from "./LineEditor.module.css";

/** The `corrections` block of docs/lines.md, as a schema for the general form. */
function correctionsSchema(definition: Definition): Json {
  const all = definition.stages.filter((stage) => stage.id);
  const titles = Object.fromEntries(all.map((stage) => [stage.id, `Step ${definition.stages.indexOf(stage) + 1}: ${stageName(stage, definition.stages.indexOf(stage))}`]));
  const step = (title: string, about: string, ids: string[]) => ({ type: "string", title, description: about, enum: ids, "x-titles": titles });
  const file = { type: "object", properties: { stage: step("Step", "", all.map((stage) => stage.id)), path: { type: "string", title: "Name of the file", description: "" } }, required: ["stage", "path"] };
  const upload = (title: string, about: string) => ({ type: "object", title, description: about, properties: { media_id: { type: "string", title: "Id of the uploaded file" }, sha256: { type: "string", title: "SHA-256" }, bytes: { type: "integer", title: "Size in bytes" } } });
  return { type: "object", required: ["file", "rerun_from"], properties: {
    file: { ...file, title: "The file that may be changed", description: "A JSON file that a step makes." },
    rerun_from: step("Start again from", "This step gets the changed file and checks it.", all.filter((stage) => isOperation(stage.kind)).map((stage) => stage.id)),
    preview_until: step("A preview ends at", "A step “Go on only if” that ends a preview.", all.filter((stage) => stage.kind === "condition").map((stage) => stage.id)),
    pictures: { type: "array", title: "Overview pictures", items: file },
    keep: { type: "object", title: "Files to take over from the version before", additionalProperties: file },
    times: { type: "array", title: "Files with times", description: "For sound or video: when each part appears.", items: file },
    guide: upload("Guide", "A text file that says what may be changed."),
    words: upload("Allowed names", "A text file with one name per line."),
    minutes: { type: "integer", title: "Minutes a new version takes", minimum: 1 },
  } };
}

export function LineSettings({ definition, onChange }: { definition: Definition; onChange: (definition: Definition) => void }) {
  const source = definition as unknown as Json;
  const change = (key: string, value: unknown) => onChange(withField(source, key, value) as unknown as Definition);
  return <details className={styles.more}><summary>Settings for the whole line</summary><div className={styles.fields}>
    <Field label="Where a person answers" help="For the steps “Ask a person”.">{(control) => <Select {...control} value={definition.review_by ?? ""} onChange={(event) => change("review_by", (event.target.value || undefined) as ProductionLine["definition"]["review_by"])}>
      <option value="">As usual</option><option value="dashboard">Only here in the dashboard</option><option value="dashboard_or_assistant">Here or through an assistant</option><option value="telegram">Only in Telegram</option></Select>}</Field>
    <fieldset className={styles.group}><legend>Corrections of a finished result</legend>
      <Checkbox label="An assistant may change the result and make it again" checked={isObject(source.corrections)} onChange={(event) => change("corrections", event.target.checked ? {} : undefined)} />
      {isObject(source.corrections) ? <SchemaFields schema={correctionsSchema(definition)} root={{}} value={asObject(source.corrections)} onChange={(next) => change("corrections", next)} /> : null}
    </fieldset>
  </div></details>;
}
