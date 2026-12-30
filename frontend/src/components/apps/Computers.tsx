import { useCallback, useEffect, useState } from "react";
import { appsApi, type AppHelpers } from "../../api/apps";
import { confirmAction } from "../../context/ConfirmContext";
import { plainError } from "../../lib/plainError";
import { useLiveRefresh } from "../../lib/useLiveRefresh";
import { Badge, Banner, Button, Checkbox, CopyField, FormField, Input } from "../ui";
import styles from "./Apps.module.css";

const gigabytes = (mb: number) => mb >= 1000 ? `${(mb / 1024).toFixed(mb >= 10_240 ? 0 : 1)} GB` : `${mb} MB`;

/** The computers that run apps: whether one is ready, what is wrong with it, and how to add one. */
export default function Computers({ projectId, onReady }: { projectId: string; onReady?: (ready: boolean) => void }) {
  const [state, setState] = useState<AppHelpers | null>(null);
  const [error, setError] = useState("");
  const [name, setName] = useState("");
  const [setup, setSetup] = useState<{ name: string; command: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [adding, setAdding] = useState(false);
  const [everywhere, setEverywhere] = useState(false);
  const load = useCallback(async () => {
    try { const next = await appsApi.helpers(projectId); setState(next); setError(""); onReady?.(next.ready); }
    catch (caught) { setError(plainError(caught, "The computers could not be loaded.")); }
  }, [onReady, projectId]);
  useEffect(() => { void load(); }, [load]);
  // A person sets one up in another window: the page shows it as soon as it answers.
  useLiveRefresh(load, Boolean(setup) || Boolean(state && !state.ready));
  const add = async () => {
    setBusy(true); setError("");
    try { setSetup(await appsApi.addHelper(projectId, name.trim() || "My computer", everywhere)); setAdding(false); await load(); }
    catch (caught) { setError(plainError(caught, "The command could not be made.")); }
    finally { setBusy(false); }
  };
  const remove = async (id: string, label: string) => {
    if (!await confirmAction({ title: `Disconnect ${label}?`, message: "Its apps can no longer be started, stopped or opened from here.", confirmLabel: "Disconnect", tone: "danger" })) return;
    try { await appsApi.removeHelper(projectId, id); await load(); } catch (caught) { setError(plainError(caught, "It could not be disconnected.")); }
  };
  const helpers = state?.helpers ?? [];
  const arrived = setup && helpers.some((item) => item.name === setup.name && item.connected);
  const form = adding || (state && !helpers.length && !setup);
  return <section className={styles.panel} aria-labelledby="computers-title">
    <div className={styles.head}><div><h2 id="computers-title">Computers that run apps</h2><p className="ui-muted">Apps run on a computer of yours with Linux, or Windows with WSL. It can be the same one as Lynewright.</p></div>
      {helpers.length && !adding ? <Button variant="secondary" onClick={() => { setSetup(null); setAdding(true); }}>Connect another one</Button> : null}</div>
    {!state && !error ? <p role="status">Looking for computers…</p> : null}
    {helpers.map((helper) => <article key={helper.helper_id} className={styles.row}>
      <div className={styles.grow}><strong>{helper.name}</strong> <Badge tone={helper.ready ? "success" : helper.connected ? "warning" : "neutral"}>{helper.ready ? "Ready" : helper.connected ? "Needs a look" : "Not connected"}</Badge>
        {helper.connected ? <p className="ui-muted">{helper.apps} of {helper.max_apps} apps · {gigabytes(helper.memory_used_mb)} of {gigabytes(helper.memory_mb)} memory in use · {gigabytes(helper.disk_free_mb)} of disk free</p> : null}
        {helper.problems.length ? <ul className={styles.problems}>{helper.problems.map((problem) => <li key={problem}>{problem.charAt(0).toUpperCase() + problem.slice(1)}{/[.!?]$/.test(problem) ? "" : "."}</li>)}</ul> : null}
        {helper.connected && !helper.opens_apps ? <p className="ui-muted">It can run apps, but pages of apps cannot be opened from it yet. Set its open address.</p> : null}</div>
      <Button variant="ghost" size="sm" onClick={() => void remove(helper.helper_id, helper.name)}>Disconnect<span className="sr-only"> {helper.name}</span></Button>
    </article>)}
    {form ? <form className={styles.form} onSubmit={(event) => { event.preventDefault(); void add(); }}>
      <FormField label="Name of the computer" htmlFor="computer-name" helpText="Only for you, to tell them apart."><Input id="computer-name" value={name} maxLength={100} placeholder="My computer" onChange={(event) => setName(event.target.value)} /></FormField>
      <Checkbox label="Also run the apps of the other projects in this workspace" checked={everywhere} onChange={(event) => setEverywhere(event.target.checked)} />
      <div className={styles.actions}><Button type="submit" busy={busy}>Connect a computer</Button>{adding ? <Button variant="secondary" onClick={() => setAdding(false)}>Cancel</Button> : null}</div>
    </form> : null}
    {setup && !arrived ? <div className={styles.form}><p>Open a terminal on that computer and run this line. It is shown only once.</p><CopyField label="Setup command" value={setup.command} /><p role="status" className="ui-muted">Waiting for the computer to answer…</p></div> : null}
    {arrived ? <Banner title="The computer answered">{helpers.find((item) => item.name === setup.name)?.ready ? "It is ready to run apps." : "See above what it still needs."}</Banner> : null}
    {error ? <Banner tone="danger">{error}</Banner> : null}
  </section>;
}
