import { useEffect, useState } from "react";
import { answersFor, appsApi, changesFor, type AppAnswers, type AppDetail, type AppQuestion, type AppVersion } from "../../api/apps";
import { api, type CredentialMetadata } from "../../api/client";
import { plainError } from "../../lib/plainError";
import { Banner, Button, Checkbox, CodeBlock, FormField, Input, KeyValue, Select } from "../ui";
import styles from "./Apps.module.css";

/** Names of stored credentials. The values never reach the browser. */
export function useCredentialNames(wanted: boolean): CredentialMetadata[] {
  const [names, setNames] = useState<CredentialMetadata[]>([]);
  useEffect(() => {
    if (!wanted) return undefined;
    let current = true;
    api.getCredentials().then((items) => { if (current) setNames(items.filter((item) => item.configured)); }).catch(() => undefined);
    return () => { current = false; };
  }, [wanted]);
  return names;
}

function Question({ question, value, credentials, onChange }: { question: AppQuestion; value: string | string[] | undefined; credentials: CredentialMetadata[]; onChange: (value: string | string[]) => void }) {
  const id = `question-${question.id.replace(/[^a-zA-Z0-9]/g, "-")}`;
  const label = question.optional ? <>{question.text} <small>(optional)</small></> : question.text;
  if (question.several || question.id === "functions") {
    const chosen = Array.isArray(value) ? value : [];
    return <fieldset className={styles.group}><legend>{label}</legend>{question.choices.map((choice) => <Checkbox key={choice.value} label={choice.label} checked={chosen.includes(choice.value)} onChange={(event) => onChange(event.target.checked ? [...chosen, choice.value] : chosen.filter((item) => item !== choice.value))} />)}</fieldset>;
  }
  const own = { id, value: typeof value === "string" ? value : "", onChange: (event: { target: { value: string } }) => onChange(event.target.value) };
  if (question.field === "secrets") return <FormField label={label} htmlFor={id} helpText={<>Passwords and keys are stored under <a href="/settings/credentials">Credentials</a>. The app gets the value only when it starts.</>}><Select {...own}><option value="">{question.optional ? "None" : "Choose…"}</option>{credentials.map((item) => <option key={item.name} value={item.name}>{item.name}</option>)}</Select></FormField>;
  if (question.choices.length) return <FormField label={label} htmlFor={id}><Select {...own}><option value="">{question.suggested ? `As found: ${question.choices.find((item) => item.value === question.suggested)?.label ?? question.suggested}` : "Choose…"}</option>{question.choices.map((choice) => <option key={choice.value} value={choice.value}>{choice.label}</option>)}</Select></FormField>;
  return <FormField label={label} htmlFor={id}><Input {...own} /></FormField>;
}

/** What will be built, in plain words, with its open questions and one clear yes. */
export default function PlanReview({ projectId, app, version, onChanged }: { projectId: string; app: AppDetail; version: AppVersion; onChanged: (app: AppDetail) => void }) {
  const [values, setValues] = useState<AppAnswers>({});
  const [busy, setBusy] = useState<"" | "answers" | "approve">("");
  const [error, setError] = useState("");
  const credentials = useCredentialNames(version.questions.some((question) => question.field === "secrets"));
  const answered = version.questions.some((question) => values[question.id]?.length);
  const open = version.questions.filter((question) => !question.optional && !question.suggested);
  const run = async (kind: "answers" | "approve", work: () => Promise<AppDetail>) => {
    setBusy(kind); setError("");
    try { onChanged(await work()); if (kind === "answers") setValues({}); }
    catch (caught) {
      setError(plainError(caught, "That did not work. Try again."));
      // The plan, a command or the computer may be another one by now. Then the next yes is for what is shown here.
      if (kind === "approve") await appsApi.get(projectId, app.id).then(onChanged).catch(() => undefined);
    }
    finally { setBusy(""); }
  };
  const save = () => run("answers", async () => {
    const answers = answersFor(version, values);
    let next = app;
    if (Object.keys(answers).length) next = await appsApi.changePlan(projectId, app.id, { answers });
    // The new look may have changed the plan, so the other answers are added to that one.
    const newest = next.versions[0];
    const changes = changesFor({ plan: newest.plan, draft: newest.draft, questions: version.questions }, values);
    return Object.keys(changes).length ? appsApi.changePlan(projectId, app.id, { changes }) : next;
  });
  const plan = version.plan;
  return <section className={styles.panel} aria-labelledby="plan-title">
    <div><h2 id="plan-title">{app.current_version ? "A new version waits for your yes" : "Look at it before it is built"}</h2>
      <p className="ui-muted">{app.current_version ? "The version that runs now goes on until the new one works." : "Nothing of it runs until you agree."}</p></div>
    {version.explain.length ? <ul className={styles.sentences}>{version.explain.map((sentence) => <li key={sentence}>{sentence}</li>)}</ul> : null}
    {version.runs_on ? <p>It will run on <strong>{version.runs_on.name}</strong>.</p> : null}
    {version.command_lines.length ? <div><h3>What its functions start</h3><ul className={styles.sentences}>{version.command_lines.map((line) => <li key={line}><code>{line}</code></li>)}</ul></div> : null}
    {version.warnings.length ? <Banner tone="warning" title="Good to know"><ul className={styles.problems}>{version.warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul></Banner> : null}
    {version.problems.length ? <Banner tone="danger" title="This is not possible yet"><ul className={styles.problems}>{version.problems.map((problem) => <li key={problem}>{problem}</li>)}</ul></Banner> : null}
    {version.questions.length ? <form className={styles.form} aria-label="Questions" onSubmit={(event) => { event.preventDefault(); void save(); }}>
      <h3>{open.length ? "Please answer" : "You may also say"}</h3>
      {version.questions.map((question) => <Question key={question.id} question={question} credentials={credentials} value={values[question.id]} onChange={(value) => setValues((current) => ({ ...current, [question.id]: value }))} />)}
      <div><Button type="submit" variant={open.length ? "primary" : "secondary"} busy={busy === "answers"} disabled={!answered}>Use these answers</Button></div>
    </form> : null}
    {plan ? <details className="ui-disclosure"><summary>Details for experts</summary>
      <KeyValue items={[{ label: "Language", value: plan.language }, { label: "Started with", value: <code>{plan.argv.join(" ") || "its container file"}</code> }, { label: "Reaches while it runs", value: plan.hosts.join(", ") || "nothing" }, { label: "Reaches while it is built", value: plan.build_hosts.join(", ") || "nothing" },
        ...(version.source_commit ? [{ label: "Commit", value: <code>{version.source_commit}</code> }] : []), { label: "Files, SHA-256", value: <code>{version.source_sha256}</code> }, { label: "Plan, SHA-256", value: <code>{version.plan_sha256}</code> }]} />
      <CodeBlock value={plan} label="The whole plan" /></details> : null}
    {error ? <Banner tone="danger">{error}</Banner> : null}
    <div className={styles.actions}><Button busy={busy === "approve"} disabled={!version.can_approve || answered || Boolean(busy)} onClick={() => void run("approve", () => appsApi.approve(projectId, app.id, version))}>Yes, build and start it</Button>
      {answered ? <span className="ui-muted">First use your answers above.</span> : !version.can_approve ? <span className="ui-muted">Something is still open above.</span> : null}</div>
  </section>;
}
