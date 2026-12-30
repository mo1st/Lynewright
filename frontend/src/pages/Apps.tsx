import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AppWindow, ArrowLeft, ExternalLink, Play, Plus, RotateCw, Square } from "lucide-react";
import { appsApi, isMoving, waitingVersion, type AppConnection, type AppDetail, type AppList, type AppSummary } from "../api/apps";
import AddApp from "../components/apps/AddApp";
import AppSettings from "../components/apps/AppSettings";
import { canStart, canStop, eventWord, sourceWord, stateTone, stateWord, when } from "../components/apps/appWords";
import Computers from "../components/apps/Computers";
import FilesEditor from "../components/apps/FilesEditor";
import { openApp } from "../components/apps/openApp";
import PlanReview from "../components/apps/PlanReview";
import { Badge, Banner, Button, EmptyState, KeyValue, PageHeader, PageState, Tabs } from "../components/ui";
import { confirmAction } from "../context/ConfirmContext";
import { isForbidden, isMissing, plainError } from "../lib/plainError";
import { useLiveRefresh } from "../lib/useLiveRefresh";
import { navigate } from "../router";
import styles from "../components/apps/Apps.module.css";

type Props = { projectId: string; projectName: string; projectLoading?: boolean };
type Failure = { kind: "error" | "permission"; text: string } | null;
const failure = (caught: unknown, fallback: string): Failure => isForbidden(caught) ? { kind: "permission", text: "You may not see the apps of this project. Ask its administrator." } : { kind: "error", text: plainError(caught, fallback) };

function AppCard({ app, busy, onAct, onOpen }: { app: AppSummary; busy: boolean; onAct: (action: "start" | "stop") => void; onOpen: () => void }) {
  const path = `/apps/${encodeURIComponent(app.id)}`;
  return <li className={styles.card}>
    <h3><a href={path} onClick={(event) => { if (event.metaKey || event.ctrlKey || event.shiftKey) return; event.preventDefault(); navigate(path); }}>{app.name}</a></h3>
    <Badge tone={stateTone(app.state)}>{stateWord(app.state)}</Badge>
    <p>{app.about || sourceWord(app)}</p>
    {["failed", "unhealthy", "waiting_to_restart", "queued"].includes(app.state) || (app.helper && !app.helper.connected) ? <p>{app.state_text}</p> : null}
    <div className={styles.actions}>
      {app.can_open ? <Button size="sm" icon={<ExternalLink size={14} aria-hidden="true" />} disabled={busy} onClick={onOpen}>Open<span className="sr-only"> {app.name}</span></Button> : null}
      {["draft", "waiting_for_approval"].includes(app.next_version?.state ?? "") ? <Button size="sm" variant={app.can_open ? "secondary" : "primary"} onClick={() => navigate(path)}>Look at it<span className="sr-only">: {app.name}</span></Button> : null}
      {canStart(app) ? <Button size="sm" variant="secondary" busy={busy} onClick={() => onAct("start")}>Start<span className="sr-only"> {app.name}</span></Button> : null}
      {canStop(app) ? <Button size="sm" variant="secondary" busy={busy} onClick={() => onAct("stop")}>Stop<span className="sr-only"> {app.name}</span></Button> : null}
    </div>
  </li>;
}

export function AppsPage({ projectId, projectName, projectLoading = false }: Props) {
  const [list, setList] = useState<AppList | null>(null);
  const [failed, setFailed] = useState<Failure>(null);
  const [error, setError] = useState("");
  const [adding, setAdding] = useState(false);
  const [busy, setBusy] = useState("");
  const [ready, setReady] = useState(true);
  const latest = useRef(0);
  const load = useCallback(async () => {
    if (!projectId) return;
    const mine = ++latest.current;
    try { const next = await appsApi.list(projectId); if (mine === latest.current) { setList(next); setFailed(null); } }
    catch (caught) { if (mine === latest.current) setFailed(isMissing(caught) ? { kind: "error", text: "This server cannot run apps yet. Update it first." } : failure(caught, "The apps could not be loaded.")); }
  }, [projectId]);
  useEffect(() => { setList(null); setAdding(false); void load(); }, [load]);
  useLiveRefresh(load, Boolean(list?.apps.some(isMoving)));
  const act = async (app: AppSummary, action: "start" | "stop" | "open") => {
    setBusy(app.id); setError("");
    try { if (action === "open") await openApp(projectId, app.id); else { await appsApi.act(projectId, app.id, action); await load(); } }
    catch (caught) { setError(plainError(caught, "That did not work. Try again.")); }
    finally { setBusy(""); }
  };
  const enabled = list?.enabled !== false;
  return <div className={styles.page}>
    <PageHeader title="Apps" description={`${projectName} · Programs and pages that run for you.`} primaryAction={list && enabled ? <Button icon={<Plus size={16} aria-hidden="true" />} aria-expanded={adding} onClick={() => setAdding((value) => !value)}>Add an app</Button> : undefined} />
    {failed && !list ? <PageState kind={failed.kind} message={failed.text} actionLabel={failed.kind === "error" ? "Try again" : undefined} onAction={failed.kind === "error" ? () => void load() : undefined} />
      : !list ? !projectLoading && !projectId ? <PageState kind="empty" title="No project yet" message="Choose or create a project first." /> : <PageState kind="loading" message="Loading apps…" />
        : <>
          {!enabled ? <Banner tone="warning" title="Apps are switched off on this server">Existing apps are shown, but nothing can be added or started. The person who runs the server can switch them on.</Banner> : null}
          {enabled && !ready ? <Banner tone="warning" title="No computer is ready to run apps">You can add an app now. To build and start it, connect a computer below.</Banner> : null}
          {error ? <Banner tone="danger" onDismiss={() => setError("")}>{error}</Banner> : null}
          {adding ? <AddApp projectId={projectId} /> : null}
          {list.apps.length ? <ul className={styles.cards} aria-label="Apps">{list.apps.map((app) => <AppCard key={app.id} app={app} busy={busy === app.id} onAct={(action) => void act(app, action)} onOpen={() => void act(app, "open")} />)}</ul>
            : adding ? null : <EmptyState title="No apps yet" description="An app is a page or a program that runs for you: a booking form, a small website, a tool from GitHub." icon={<AppWindow size={20} />} action={<Button variant="secondary" onClick={() => navigate("/start")}>Start from an idea</Button>} />}
          {enabled ? <Computers projectId={projectId} onReady={setReady} /> : null}
        </>}
  </div>;
}

type Tab = "overview" | "versions" | "log" | "files" | "settings";

export function AppDetailPage({ appId, projectId }: { appId: string; projectId: string }) {
  const [app, setApp] = useState<AppDetail | null>(null);
  const [failed, setFailed] = useState<Failure>(null);
  const [tab, setTab] = useState<Tab>("overview");
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const [connected, setConnected] = useState<AppConnection | null>(null);
  const latest = useRef(0);
  const show = useCallback((next: AppDetail) => { latest.current += 1; setApp(next); setFailed(null); }, []);
  const load = useCallback(async () => {
    if (!projectId) return;
    const mine = ++latest.current;
    try { const next = await appsApi.get(projectId, appId); if (mine === latest.current) { setApp(next); setFailed(null); } }
    catch (caught) { if (mine === latest.current) setFailed(isMissing(caught) ? { kind: "error", text: "This app does not exist in this project. It may have been deleted." } : failure(caught, "The app could not be loaded.")); }
  }, [appId, projectId]);
  useEffect(() => { setApp(null); setTab("overview"); setConnected(null); void load(); }, [load]);
  useLiveRefresh(load, Boolean(app && isMoving(app)));
  const run = async (what: string, work: () => Promise<unknown>) => {
    setBusy(what); setError("");
    try { await work(); } catch (caught) { setError(plainError(caught, "That did not work. Try again.")); } finally { setBusy(""); }
  };
  const back = <div><Button variant="ghost" size="sm" icon={<ArrowLeft size={16} aria-hidden="true" />} onClick={() => navigate("/apps")}>All apps</Button></div>;
  if (!app) return <div className={styles.page}>{back}{failed ? <PageState kind={failed.kind} message={failed.text} actionLabel="Try again" onAction={() => void load()} /> : <PageState kind="loading" message="Loading the app…" />}</div>;
  const waiting = waitingVersion(app);
  const act = (action: "start" | "stop" | "restart") => run(action, async () => show(await appsApi.act(projectId, app.id, action)));
  return <div className={styles.page}>
    {back}
    <PageHeader title={app.name} description={app.about || sourceWord(app)}
      primaryAction={app.can_open ? <Button icon={<ExternalLink size={16} aria-hidden="true" />} busy={busy === "open"} onClick={() => void run("open", () => openApp(projectId, app.id))}>Open</Button> : canStart(app) ? <Button icon={<Play size={16} aria-hidden="true" />} busy={busy === "start"} onClick={() => void act("start")}>Start</Button> : undefined}
      secondaryAction={canStop(app) ? <><Button variant="secondary" icon={<RotateCw size={16} aria-hidden="true" />} busy={busy === "restart"} onClick={() => void act("restart")}>Start again</Button><Button variant="secondary" icon={<Square size={14} aria-hidden="true" />} busy={busy === "stop"} onClick={() => void act("stop")}>Stop</Button></> : undefined} />
    <div className={styles.actions} role="status"><Badge tone={stateTone(app.state)}>{stateWord(app.state)}</Badge><span>{app.state_text}</span></div>
    {error ? <Banner tone="danger" onDismiss={() => setError("")}>{error}</Banner> : null}
    <Tabs label="Parts of this app" active={tab} onChange={setTab} tabs={[{ key: "overview", label: "Overview" }, { key: "versions", label: "Versions", count: app.versions.length }, { key: "log", label: "Log" }, { key: "files", label: "Files" }, { key: "settings", label: "Settings" }]} />
    {tab === "overview" ? <>
      {waiting ? <PlanReview key={waiting.id} projectId={projectId} app={app} version={waiting} onChanged={show} /> : null}
      <Overview app={app} />
      <section className={styles.panel} aria-labelledby="line-title">
        <div className={styles.head}><div><h2 id="line-title">Use it in a line</h2><p className="ui-muted">{app.connection_outdated ? "The app has changed since it was connected. Connect it again, so that lines know its new functions." : app.integration_id ? "It is connected. Its functions are tools under Integrations." : "Then the steps of a line can call what this app does."}</p></div>
          <div className={styles.actions}>{app.integration_id ? <Button variant="secondary" onClick={() => navigate(`/integrations/${encodeURIComponent(app.integration_id!)}`)}>Show its tools</Button> : null}{!app.integration_id || app.connection_outdated ? <Button variant="secondary" busy={busy === "connect"} disabled={app.state !== "running"} onClick={() => void run("connect", async () => { setConnected(await appsApi.connect(projectId, app.id)); await load(); })}>{app.integration_id ? "Connect again" : "Connect it"}</Button> : null}</div></div>
        {app.state !== "running" && !app.integration_id ? <p className="ui-muted">Start the app first.</p> : null}
        {connected ? <Banner title={`${connected.operations.length} ${connected.operations.length === 1 ? "function" : "functions"} found`}>{connected.operations.slice(0, 8).map((item) => item.description || item.id).join(" · ")}<br />Choose under “Show its tools” which of them lines may use.</Banner> : null}
      </section>
    </> : null}
    {tab === "versions" ? <Versions app={app} busy={busy} onBack={(id, number) => void (async () => {
      if (await confirmAction({ title: `Go back to version ${number}?`, message: "The app starts again with that version. What is stored in it stays.", confirmLabel: "Go back" })) await run(id, async () => show(await appsApi.rollback(projectId, app.id, id)));
    })()} /> : null}
    {tab === "log" ? <Log projectId={projectId} app={app} /> : null}
    {tab === "files" ? <FilesEditor projectId={projectId} app={app} onSaved={(next) => { show(next); setTab("overview"); }} /> : null}
    {tab === "settings" ? <AppSettings key={app.versions[0]?.id} projectId={projectId} app={app} onChanged={show} /> : null}
  </div>;
}

function Overview({ app }: { app: AppDetail }) {
  const version = app.versions.find((item) => item.id === app.current_version?.id) ?? app.versions.find((item) => item.error) ?? null;
  const newest = app.versions[0];
  const plan = version?.plan;
  return <>
    {newest?.error ? <Banner tone="danger" title={app.current_version && !newest.in_use ? "The newest version did not work" : "It did not work"}>{newest.error}</Banner> : null}
    {version && plan ? <section className={styles.panel} aria-labelledby="about-title">
      <h2 id="about-title">What it is and what it may do</h2>
      <ul className={styles.sentences}>{version.explain.map((sentence) => <li key={sentence}>{sentence}</li>)}</ul>
      <KeyValue items={[
        { label: "Version", value: version.number }, { label: "Runs on", value: app.helper ? `${app.helper.name}${app.helper.connected ? "" : " (not connected)"}` : "No computer yet" },
        { label: "May reach", value: plan.hosts.join(", ") || "Nothing outside" }, { label: "Secrets it gets", value: plan.secrets.map((item) => item.name).join(", ") || "None" },
        { label: "Memory", value: app.memory_mb !== null ? `${app.memory_mb} of ${plan.limits.memory_mb} MB` : `At most ${plan.limits.memory_mb} MB` }, { label: "Processors", value: `At most ${plan.limits.cpu_millis / 1000}` },
        ...(plan.data_path ? [{ label: "Stored data", value: `At most ${plan.limits.data_mb} MB` }] : []), ...(app.restarts ? [{ label: "Started again by itself", value: `${app.restarts} times` }] : []),
      ]} />
    </section> : null}
    {app.events.length ? <details className="ui-disclosure"><summary>What happened</summary><ul className={styles.sentences}>{app.events.slice(0, 20).map((event, index) => <li key={`${event.at}-${index}`}>{eventWord(event)} <span className="ui-muted">· {when(event.at)}</span></li>)}</ul></details> : null}
  </>;
}

function Versions({ app, busy, onBack }: { app: AppDetail; busy: string; onBack: (id: string, number: number) => void }) {
  return <section className={styles.panel} aria-labelledby="versions-title"><div><h2 id="versions-title">Versions</h2><p className="ui-muted">Every version that you agreed to can be used again.</p></div>
    {app.versions.map((version) => <article key={version.id} className={styles.row}>
      <div className={styles.grow}><strong>Version {version.number}</strong> <Badge tone={version.in_use ? "success" : stateTone(version.state)}>{version.in_use ? "In use" : version.approved_at && !["failed", "queued", "building", "starting"].includes(version.state) ? "Earlier version" : stateWord(version.state)}</Badge>
        <p className="ui-muted">{when(version.created_at)}{version.approved_by ? ` · agreed by ${version.approved_by}` : ""}</p>{version.error ? <p>{version.error}</p> : null}</div>
      {version.can_start && !version.in_use ? <Button size="sm" variant="secondary" busy={busy === version.id} onClick={() => onBack(version.id, version.number)}>Go back to this one<span className="sr-only">: version {version.number}</span></Button> : null}
    </article>)}</section>;
}

function Log({ projectId, app }: { projectId: string; app: AppDetail }) {
  const [log, setLog] = useState<{ text: string; note: string } | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    try { setLog(await appsApi.logs(projectId, app.id)); setError(""); } catch (caught) { setError(plainError(caught, "The log could not be loaded.")); }
  }, [app.id, projectId]);
  useEffect(() => { void load(); }, [load, app.state]);
  useLiveRefresh(load, useMemo(() => isMoving(app) || app.state === "running", [app]));
  return <section className={styles.panel} aria-labelledby="log-title">
    <div className={styles.head}><div><h2 id="log-title">Log</h2><p className="ui-muted">The last lines that the program wrote.</p></div><Button variant="secondary" size="sm" onClick={() => void load()}>Refresh</Button></div>
    {error ? <Banner tone="danger">{error}</Banner> : null}{log?.note ? <Banner tone="warning">{log.note}</Banner> : null}
    {log ? log.text ? <pre className={styles.log} tabIndex={0} aria-label="Log lines">{log.text}</pre> : <p>It has not written anything yet.</p> : error ? null : <p role="status">Loading the log…</p>}
  </section>;
}
