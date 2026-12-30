import { useState } from "react";
import { Plus } from "lucide-react";
import { appsApi, type AppDetail, type AppSummary } from "../../api/apps";
import { confirmAction } from "../../context/ConfirmContext";
import { plainError } from "../../lib/plainError";
import { navigate } from "../../router";
import { Banner, Button, Checkbox, FormField, Input, Select } from "../ui";
import { useCredentialNames } from "./PlanReview";
import styles from "./Apps.module.css";

type Pair = { key: number; name: string; value: string };
type Limits = { memory_mb: string; cpu: string; data_mb: string };
let counter = 0;
const pairs = (items: Array<[string, string]>): Pair[] => items.map(([name, value]) => ({ key: (counter += 1), name, value }));

/** Rows of a name and a value. The key of a row never changes, so typing a name keeps the cursor. */
function Pairs({ title, help, rows, credentials, addLabel, onChange }: { title: string; help: string; rows: Pair[]; credentials?: string[]; addLabel: string; onChange: (rows: Pair[]) => void }) {
  const set = (key: number, change: Partial<Pair>) => onChange(rows.map((row) => row.key === key ? { ...row, ...change } : row));
  return <fieldset className={styles.group}><legend>{title}</legend><p className="ui-muted">{help}</p>
    {rows.map((row, index) => <div key={row.key} className={styles.pairs}>
      <FormField label="Name" htmlFor={`pair-name-${row.key}`}><Input id={`pair-name-${row.key}`} value={row.name} spellCheck={false} onChange={(event) => set(row.key, { name: event.target.value })} /></FormField>
      <FormField label="Value" htmlFor={`pair-value-${row.key}`}>{credentials ? <Select id={`pair-value-${row.key}`} value={row.value} onChange={(event) => set(row.key, { value: event.target.value })}><option value="">Choose…</option>{[...new Set([...credentials, ...(row.value ? [row.value] : [])])].map((name) => <option key={name} value={name}>{name}</option>)}</Select>
        : <Input id={`pair-value-${row.key}`} value={row.value} onChange={(event) => set(row.key, { value: event.target.value })} />}</FormField>
      <Button variant="ghost" onClick={() => onChange(rows.filter((item) => item.key !== row.key))}>Remove<span className="sr-only"> {row.name || `row ${index + 1}`}</span></Button>
    </div>)}
    <div><Button size="sm" variant="secondary" icon={<Plus size={14} aria-hidden="true" />} onClick={() => onChange([...rows, ...pairs([["", ""]])])}>{addLabel}</Button></div>
  </fieldset>;
}

export default function AppSettings({ projectId, app, onChanged }: { projectId: string; app: AppDetail; onChanged: (app: AppDetail) => void }) {
  const plan = app.versions[0]?.plan;
  const [name, setName] = useState(app.name);
  const [about, setAbout] = useState(app.about);
  const [open, setOpen] = useState<AppSummary["open_mode"]>(app.open_mode);
  const [environment, setEnvironment] = useState(() => pairs(Object.entries(plan?.environment ?? {})));
  const [secrets, setSecrets] = useState(() => pairs((plan?.secrets ?? []).map((item) => [item.name, item.credential_ref])));
  const [hosts, setHosts] = useState((plan?.hosts ?? []).join(", "));
  const [limits, setLimits] = useState<Limits>({ memory_mb: String(plan?.limits.memory_mb ?? ""), cpu: String((plan?.limits.cpu_millis ?? 0) / 1000), data_mb: String(plan?.limits.data_mb ?? "") });
  const [removeData, setRemoveData] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState({ where: "", text: "" });
  const [saved, setSaved] = useState("");
  const credentials = useCredentialNames(true).map((item) => item.name);
  const run = async (where: string, work: () => Promise<AppDetail>, done: string) => {
    setBusy(where); setError({ where: "", text: "" }); setSaved("");
    try { onChanged(await work()); setSaved(done); } catch (caught) { setError({ where, text: plainError(caught, "It could not be saved.") }); }
    finally { setBusy(""); }
  };
  const savePlan = () => {
    const amounts = { memory_mb: Number(limits.memory_mb), cpu_millis: Math.round(Number(limits.cpu.replace(",", ".")) * 1000), data_mb: Number(limits.data_mb) };
    const bad = Object.values(amounts).some((amount) => !Number.isInteger(amount) || amount < 0) ? "Write the limits as numbers." : [...environment, ...secrets].some((row) => !row.name.trim() && row.value) ? "A value has no name yet." : secrets.some((row) => row.name.trim() && !row.value) ? "Choose a stored value for each secret." : "";
    if (bad) { setError({ where: "plan", text: bad }); return; }
    void run("plan", () => appsApi.changePlan(projectId, app.id, { changes: {
      environment: Object.fromEntries(environment.filter((row) => row.name.trim()).map((row) => [row.name.trim(), row.value])), secrets: secrets.filter((row) => row.name.trim()).map((row) => ({ name: row.name.trim(), credential_ref: row.value })),
      hosts: hosts.split(/[\s,]+/).filter(Boolean), limits: amounts,
    } }), "Saved as a new version. It waits for your yes under Overview.");
  };
  const remove = async () => {
    const line = app.integration_id ? " Lines that use it stop working." : "";
    if (!await confirmAction({ title: `Delete ${app.name}?`, message: `${removeData ? "The app and everything stored in it are deleted for good. This cannot be undone." : "The app is deleted. What it stored stays on the computer that ran it."}${line}`, confirmLabel: removeData ? "Delete app and data" : "Delete app", tone: "danger" })) return;
    setBusy("delete");
    try { await appsApi.remove(projectId, app.id, removeData); navigate("/apps"); } catch (caught) { setError({ where: "delete", text: plainError(caught, "It could not be deleted.") }); setBusy(""); }
  };
  const problem = (where: string) => error.where === where ? <Banner tone="danger">{error.text}</Banner> : null;
  return <>
    <form className={styles.panel} aria-labelledby="settings-title" onSubmit={(event) => { event.preventDefault(); void run("settings", () => appsApi.update(projectId, app.id, { name: name.trim(), about: about.trim(), open_mode: open }), "Saved."); }}>
      <h2 id="settings-title">Name and visitors</h2>
      <div className={styles.form}>
        <FormField label="Name" htmlFor="settings-name"><Input id="settings-name" required maxLength={80} value={name} onChange={(event) => setName(event.target.value)} /></FormField>
        <FormField label="What is it for?" htmlFor="settings-about"><Input id="settings-about" value={about} maxLength={500} onChange={(event) => setAbout(event.target.value)} /></FormField>
        <FormField label="Who can open its page?" htmlFor="settings-open" helpText={open === "public" ? "Everyone who knows the address can open it, also people without an account here." : undefined}><Select id="settings-open" value={open} onChange={(event) => setOpen(event.target.value as AppSummary["open_mode"])}><option value="private">Only people of this project</option><option value="public">Everyone with the address</option><option value="closed">Nobody, only lines use it</option></Select></FormField>
        {problem("settings")}<div><Button type="submit" busy={busy === "settings"} disabled={!name.trim()}>Save</Button></div>
      </div>
    </form>
    {plan ? <form className={styles.panel} aria-labelledby="values-title" onSubmit={(event) => { event.preventDefault(); savePlan(); }}>
      <div><h2 id="values-title">Values, secrets and limits</h2><p className="ui-muted">A change makes a new version that waits for your yes.</p></div>
      <details className="ui-disclosure"><summary>Values that the program reads ({environment.length})</summary><Pairs title="Values" help="Some of them are needed so that it can start: change only what you know. Do not write passwords here." rows={environment} addLabel="Add a value" onChange={setEnvironment} /></details>
      <Pairs title="Secrets" help="Passwords and keys stay in Credentials. Here you only choose which one the app gets." rows={secrets} credentials={credentials} addLabel="Add a secret" onChange={setSecrets} />
      <FormField label="Addresses it may reach" htmlFor="settings-hosts" helpText="Names of servers, separated by commas. Empty: none."><Input id="settings-hosts" value={hosts} placeholder="api.example.com" onChange={(event) => setHosts(event.target.value)} /></FormField>
      <div className={styles.limits}>
        <FormField label="Memory (MB)" htmlFor="limit-memory"><Input id="limit-memory" inputMode="numeric" value={limits.memory_mb} onChange={(event) => setLimits({ ...limits, memory_mb: event.target.value })} /></FormField>
        <FormField label="Processors" htmlFor="limit-cpu"><Input id="limit-cpu" inputMode="decimal" value={limits.cpu} onChange={(event) => setLimits({ ...limits, cpu: event.target.value })} /></FormField>
        <FormField label="Stored data (MB)" htmlFor="limit-data"><Input id="limit-data" inputMode="numeric" value={limits.data_mb} onChange={(event) => setLimits({ ...limits, data_mb: event.target.value })} /></FormField>
      </div>
      {problem("plan")}<div><Button type="submit" busy={busy === "plan"}>Save as a new version</Button></div>
    </form> : null}
    <p role="status" className="ui-muted">{saved}</p>
    <section className={styles.panel} aria-labelledby="delete-title">
      <div><h2 id="delete-title">Delete this app</h2><p className="ui-muted">It stops and disappears here at once.{app.integration_id ? " Lines that use it stop working." : ""}</p></div>
      <Checkbox label="Also delete everything stored in it. This cannot be undone." checked={removeData} onChange={(event) => setRemoveData(event.target.checked)} />
      {problem("delete")}<div><Button variant="danger" busy={busy === "delete"} onClick={() => void remove()}>Delete app</Button></div>
    </section>
  </>;
}
