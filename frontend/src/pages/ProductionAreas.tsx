import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent, type ReactNode } from "react";
import { Activity, ArrowLeft, Bell, Check, CheckCircle2, ChevronDown, Circle, GitBranch, Image as ImageIcon, ListChecks, MessageSquareText, Play, RefreshCw, RotateCcw, Shapes, ShieldCheck, Workflow, XCircle } from "lucide-react";
import { attentionApi, type LineRow, type LineState, type RunFacts, type RunRow, type WaitingItem } from "../api/attentionClient";
import { integrationManagementApi } from "../api/integrationManagementClient";
import { productionLinesApi, type ProductionLine, type ProductionOperation, type ProductionReviewItem, type ProductionRun, type ProductionRunStage, type ProductionStage, type ProductionStageItems } from "../api/productionLinesClient";
import { useAttention } from "../context/AttentionContext";
import { useProject } from "../context/ProjectContext";
import { confirmAction } from "../context/ConfirmContext";
import { asksYou, lineTitle, sortLines, startedByText } from "../lib/attention";
import { statusLabel, stepKindLabel } from "../lib/status";
import { absoluteTime, duration, relativeTime } from "../lib/time";
import { navigate } from "../router";
import type { IntegrationManagementSummary } from "../types";
import { Badge, Banner, Button, Checkbox, CopyField, Dialog, EmptyState, FormField, Input, KeyValue, PageHeader, Select, StatusBadge, Switch, Table, Tabs, Textarea, useToast, type TableColumn } from "../components/ui";
import { HeldBadge, HeldBanner, HoldButton } from "../components/production/HoldControls";
import { RunFailureCard, TelegramQuestion } from "../components/production/RunFacts";
import { FileChooser } from "../components/production/FileChooser";
import { fileStartValues } from "../components/production/line-editor/SchemaFields";
import { AssistantQuestion } from "../components/production/AssistantQuestion";
import TypedMediaPreview, { previewKind } from "../components/production/TypedMediaPreview";
import { OperatorApprovalsPanel } from "../components/operator/OperatorApprovalsPanel";
import styles from "./ProductionAreas.module.css";

type ProductionPageProps = { projectId: string; projectName: string; projectLoading?: boolean };
type VarsRow = { key: string; value: string; kind: "text" | "number" | "boolean" | "file"; needed?: boolean };
const ACTIVE = new Set(["queued", "running", "waiting"]);

function object(value: unknown): Record<string, unknown> { return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {}; }
function str(value: unknown): string { return value == null ? "" : typeof value === "string" ? value : typeof value === "number" || typeof value === "boolean" ? String(value) : ""; }
function statusTone(value: string): "neutral" | "success" | "warning" | "danger" | "info" {
  if (["done", "completed", "enabled", "approved"].includes(value)) return "success";
  if (["running", "queued", "waiting", "active"].includes(value)) return "info";
  if (["failed", "rejected", "cancelled", "disabled", "denied"].includes(value)) return "danger";
  if (["skipped", "done_with_errors"].includes(value)) return "warning";
  return "neutral";
}
function stageTitle(stage: ProductionStage): string { return str(stage.label || stage.title) || statusLabel(str(stage.id).replaceAll("-", " ")); }
/** One row for each value the line cannot run without, or one empty row. A nested name needs an object, which this form cannot make. */
function startRows(line: ProductionLine, operations: ProductionOperation[]): VarsRow[] {
  const files = fileStartValues(line.definition.stages as Parameters<typeof fileStartValues>[0], operations);
  const needed = (line.inputs?.required ?? []).filter((item) => !item.name.includes("."));
  return needed.length ? needed.map((item) => ({ key: item.name, value: "", kind: files.has(item.name) ? "file" : "text", needed: true })) : [{ key: "", value: "", kind: "text" }];
}
function routeForLine(lineId: string): string { return `/lines/${encodeURIComponent(lineId)}`; }
function routeForRun(runId: string): string { return `/runs/${encodeURIComponent(runId)}`; }
function operationIdentity(stage: ProductionStage, operations: ProductionOperation[]): ProductionOperation | undefined {
  const id = str(stage.operation_id);
  return operations.find((item) => id && item.operation_id === id) || operations.find((item) => item.contract === stage.contract && item.operation === stage.operation);
}
function sourceLabel(operation: ProductionOperation | undefined, integrations: IntegrationManagementSummary[], kind: string): string {
  if (!operation) return stepKindLabel(kind);
  const id = str(operation.integration_id);
  return integrations.find((item) => item.integration.id === id)?.integration.name || id || operation.kind;
}
function MediaThumb({ url, label, mime, onOpen }: { url: string; label: string; mime: string; onOpen: () => void }) {
  const [broken, setBroken] = useState(false);
  const preview = <TypedMediaPreview kind="image" label={label} mime={mime} value={url} onAvailable={(available) => setBroken(!available)} />;
  return broken ? preview : <Button variant="ghost" type="button" className={styles.mediaThumbButton} aria-label={`Preview ${label}`} onClick={onOpen}>{preview}</Button>;
}
function MediaList({ value }: { value: unknown }) {
  const [selected, setSelected] = useState<{ url: string; label: string } | null>(null);
  const rawItems = Array.isArray(value) ? value : [];
  return <>
    <div className={styles.mediaList}>{rawItems.map((raw, index) => {
    const media = object(raw); const url = str(media.url ?? media.value ?? media.ref); if (!url || url.startsWith("managed://")) return null;
    const mime = str(media.content_type ?? media.mime); const label = str(media.label ?? media.name ?? media.type) || `Output ${index + 1}`;
    const kind = str(media.kind ?? media.type) || (mime.startsWith("image/") ? "image" : "download");
    const isImage = kind === "image" || mime.startsWith("image/");
    return <div className={styles.mediaItem} key={`${url}-${index}`}>{isImage ? <MediaThumb url={url} label={label} mime={mime} onOpen={() => setSelected({ url, label })} /> : <TypedMediaPreview kind={kind} label={label} mime={mime} value={url} />}</div>;
    })}</div>
    <Dialog open={Boolean(selected)} title={selected?.label || "Media preview"} onClose={() => setSelected(null)} className={styles.mediaPreviewDialog}>
      {selected ? <img className={styles.mediaFullPreview} src={selected.url} alt={selected.label} /> : null}
    </Dialog>
  </>;
}
function OutputViewer({ output }: { output: Record<string, unknown> }) {
  const values = [...(Array.isArray(output.outputs) ? output.outputs : []), ...(Array.isArray(output.media_previews) ? output.media_previews : []), ...(Array.isArray(output.media_refs) ? output.media_refs : [])];
  if (Array.isArray(output.items)) for (const raw of output.items) {
    const item = object(raw);
    const previews = Array.isArray(item.media_previews) ? item.media_previews : [];
    const refs = Array.isArray(item.media_refs) ? item.media_refs : [];
    for (const media of previews.length ? previews : refs) values.push({ ...object(media), label: str(item.label ?? item.title ?? item.name) || "Review item" });
  }
  const text = Object.entries(output).filter(([key]) => !["outputs", "media_previews", "media_refs"].includes(key));
  return <div className={styles.outputViewer}>
    {values.length ? <MediaList value={values} /> : null}
    {text.length ? <KeyValue className={styles.outputValues} items={text.map(([key, value]) => ({ label: key.replace(/[_-]/g, " "), value: typeof value === "string" || typeof value === "number" || typeof value === "boolean" ? String(value) : Array.isArray(value) ? `${value.length} items` : value == null ? "—" : "Structured data" }))} /> : null}
    <details className={styles.jsonDisclosure}><summary>View formatted JSON</summary><pre>{JSON.stringify(output, null, 2)}</pre></details>
  </div>;
}
function EmptyAction({ title, description, action, onAction, icon }: { title: string; description: string; action: string; onAction: () => void; icon?: ReactNode }) {
  return <EmptyState title={title} description={description} icon={icon} action={<Button onClick={onAction}>{action}</Button>} className={styles.areaEmpty} />;
}

const LINE_FILTERS: Array<{ value: LineState | "on"; label: string }> = [
  { value: "waiting", label: "Waiting" }, { value: "failed", label: "Failed" }, { value: "partial", label: "Partly done" }, { value: "held", label: "On hold" }, { value: "running", label: "Running" }, { value: "on", label: "Switched on" }, { value: "off", label: "Switched off" },
];
const lineMatches = (line: LineRow, filter: string) => !filter || (filter === "held" ? Boolean(line.held) : filter === "on" ? line.enabled : line.state === filter);

export function LinesPage({ projectId, projectName, projectLoading = false, stateFilter = "" }: ProductionPageProps & { stateFilter?: string }) {
  const [lines, setLines] = useState<LineRow[]>([]);
  const [loading, setLoading] = useState(true); const [error, setError] = useState(""); const [search, setSearch] = useState(""); const [filter, setFilter] = useState(stateFilter); const [visible, setVisible] = useState(20);
  const load = useCallback(async () => {
    if (projectLoading) return;
    if (!projectId) { setLines([]); setLoading(false); return; }
    try { setLines((await attentionApi.lines(projectId)).items); setError(""); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Lines could not be loaded."); }
    finally { setLoading(false); }
  }, [projectId, projectLoading]);
  useEffect(() => { setLoading(true); void load(); }, [load]);
  useEffect(() => { setFilter(stateFilter); }, [stateFilter]);
  const found = useMemo(() => sortLines(lines.filter((line) => `${line.name} ${line.version_label} ${line.id}`.toLowerCase().includes(search.trim().toLowerCase()))), [lines, search]);
  const filtered = useMemo(() => found.filter((line) => lineMatches(line, filter)), [found, filter]);
  const columns: Array<TableColumn<LineRow>> = [
    { key: "name", header: "Name", card: "title", render: (line) => <span className={styles.lineName}><strong>{line.name}</strong>{line.version_label ? <small>{line.version_label}</small> : null}</span> },
    { key: "state", header: "Status", card: "wide", render: (line) => <span className={styles.lineState}><span className={styles.actionGroup}>{line.state && !(line.state === "held") ? <StatusBadge status={line.state} /> : line.held ? null : <Badge tone="success">On</Badge>}<HeldBadge state={line} /></span>{line.reason ? <small className={styles.reason}>{line.reason}</small> : null}</span> },
    { key: "lastRun", header: "Last run", render: (line) => line.last_run ? <span className={styles.lastRun}><time title={absoluteTime(line.last_run.created_at)}>{relativeTime(line.last_run.created_at)}</time></span> : <span className={styles.muted}>No runs yet</span> },
    { key: "weekly", header: "Runs this week", render: (line) => line.runs_this_week },
    { key: "stages", header: "Steps", card: "hidden", render: (line) => <span className={styles.stageStrip} title={line.stages.join(", ")}>{line.stages.length} steps: {line.stages.slice(0, 3).join(", ")}{line.stages.length > 3 ? ` and ${line.stages.length - 3} more` : ""}</span> },
  ];
  const choose = (next: string) => { setFilter(next); setVisible(20); navigate(`/lines${next ? `?status=${next}` : ""}`); };
  return <div className={styles.page}>
    <PageHeader title="Lines" description={`${projectName} · Lines that need you come first.`} primaryAction={<Button onClick={() => navigate("/lines?line_id=new&edit=1")}>Create line</Button>} />
    <div className={styles.filters}><FormField label="Search lines" htmlFor="line-search"><Input id="line-search" type="search" placeholder="Search by name" value={search} onChange={(event) => { setSearch(event.target.value); setVisible(20); }} /></FormField><FormField label="Show" htmlFor="line-state-filter"><Select id="line-state-filter" value={filter} onChange={(event) => choose(event.target.value)}><option value="">All lines ({found.length})</option>{LINE_FILTERS.map((item) => <option key={item.value} value={item.value}>{item.label} ({found.filter((line) => lineMatches(line, item.value)).length})</option>)}</Select></FormField><Button variant="secondary" onClick={() => { setLoading(true); void load(); }} icon={<RefreshCw size={16} />}>Refresh</Button></div>
    {error ? <p className={styles.error} role="alert">{error}</p> : null}
    {filtered.length ? <><Table cards columns={columns} rows={filtered.slice(0, visible)} getRowKey={(line) => line.id} loading={loading} label="Production lines" onRowClick={(line) => navigate(routeForLine(line.id))} />{filtered.length > visible ? <div className={styles.loadMore}><Button variant="secondary" onClick={() => setVisible((count) => count + 20)}>Load more</Button></div> : null}</>
      : !loading ? search || filter ? <EmptyState title="No matching lines" description="Try a different name or show all lines." icon={<Workflow size={20} />} action={<Button variant="secondary" onClick={() => { setSearch(""); choose(""); }}>Show all lines</Button>} /> : <EmptyAction title="No lines yet" description="Create a line from declared operations and review gates." action="Create line" onAction={() => navigate("/lines?line_id=new&edit=1")} icon={<Workflow size={20} />} /> : <p role="status">Loading lines…</p>}
  </div>;
}

const LINE_RUNS = 50;

export function LineDetailPage({ lineId, projectId, projectName }: ProductionPageProps & { lineId: string }) {
  const [line, setLine] = useState<ProductionLine | null>(null); const [runs, setRuns] = useState<RunRow[]>([]); const [runTotal, setRunTotal] = useState(0); const [operations, setOperations] = useState<ProductionOperation[]>([]); const [integrations, setIntegrations] = useState<IntegrationManagementSummary[]>([]);
  const [loading, setLoading] = useState(true); const [error, setError] = useState(""); const [tab, setTab] = useState(new URLSearchParams(window.location.search).get("tab") || "runs"); const [startOpen, setStartOpen] = useState(false); const [vars, setVars] = useState<VarsRow[]>([{ key: "", value: "", kind: "text" }]); const [busy, setBusy] = useState(false); const [lineName, setLineName] = useState(""); const [reviewBy, setReviewBy] = useState<"dashboard" | "dashboard_or_assistant" | "telegram">("dashboard");
  const { addToast } = useToast(); const { projects = [] } = useProject(); const reportTabAvailable = false;
  const load = useCallback(async () => {
    try {
      const [lineData, runData] = await Promise.all([productionLinesApi.line(lineId), attentionApi.runs({ lineId, limit: LINE_RUNS })]);
      setLine(lineData); setRuns(runData.items); setRunTotal(runData.total); setError("");
    } catch (caught) { setLine((current) => current?.id === lineId ? current : null); setError(caught instanceof Error ? caught.message : "Line details could not be loaded."); }
    finally { setLoading(false); }
  }, [lineId]);
  // Only names on the steps depend on these two, and they are slow: the page does not wait for them.
  const lineProject = line?.project_id || projectId;
  useEffect(() => {
    let active = true;
    if (lineProject) productionLinesApi.operations(lineProject).then((response) => { if (active) setOperations(response.items); }).catch(() => undefined);
    integrationManagementApi.list(60_000).then((response) => { if (active) setIntegrations(response.items); }).catch(() => undefined);
    return () => { active = false; };
  }, [lineProject]);
  useEffect(() => { setLoading(true); void load(); }, [load]);
  useEffect(() => { if (line) { setLineName(line.name); setReviewBy(line.definition.review_by ?? "dashboard"); } }, [line?.id, line?.name, line?.definition.review_by]);
  useEffect(() => { const update = () => setTab(new URLSearchParams(window.location.search).get("tab") || "runs"); window.addEventListener("popstate", update); window.addEventListener("lynewright:navigate", update); return () => { window.removeEventListener("popstate", update); window.removeEventListener("lynewright:navigate", update); }; }, []);
  const stages = line?.definition.stages ?? [];
  const activeRuns = useMemo(() => runs.filter((run) => ACTIVE.has(run.status)), [runs]);
  async function startRun(event: FormEvent) {
    event.preventDefault(); if (!line) return;
    const named = vars.filter((item) => item.key.trim());
    if (new Set(named.map((item) => item.key.trim())).size !== named.length) { setError("Run input names must be unique."); return; }
    const values = Object.fromEntries(named.map((item) => [item.key.trim(), item.kind === "number" ? Number(item.value) : item.kind === "boolean" ? item.value === "true" : item.value]));
    setBusy(true); setError("");
    try { const run = await productionLinesApi.start(line.id, line.project_id || projectId, values); setStartOpen(false); addToast({ tone: "success", message: run.held ? "Run created. It waits until the line is released." : "Run started." }); navigate(routeForRun(run.id)); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The run could not be started."); }
    finally { setBusy(false); }
  }
  async function toggleEnabled(enabled: boolean) {
    if (!line) return;
    try { const saved = await productionLinesApi.updateLine(line.id, { enabled }); setLine((current) => ({ ...saved, inputs: current?.inputs })); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Line settings could not be saved."); }
  }
  async function changeHold(change: () => Promise<unknown>, message: string) {
    setBusy(true); setError("");
    try { await change(); addToast({ tone: "success", message }); await load(); return true; }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The hold could not be changed."); return false; }
    finally { setBusy(false); }
  }
  async function saveName(event: FormEvent) {
    event.preventDefault(); if (!line || !lineName.trim()) return;
    try { const saved = await productionLinesApi.updateLine(line.id, { name: lineName.trim() }); setLine((current) => ({ ...saved, inputs: current?.inputs })); addToast({ tone: "success", message: "Line settings saved." }); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Line settings could not be saved."); }
  }
  async function saveReviewAccess(value: "dashboard" | "dashboard_or_assistant" | "telegram") {
    if (!line) return;
    setReviewBy(value);
    try {
      const saved = await productionLinesApi.updateLine(line.id, { definition: { ...line.definition, review_by: value } });
      setLine((current) => ({ ...saved, inputs: current?.inputs })); addToast({ tone: "success", message: "Review access saved." });
    } catch (caught) { setError(caught instanceof Error ? caught.message : "Review access could not be saved."); setReviewBy(line.definition.review_by ?? "dashboard"); }
  }
  async function removeLine() {
    if (!line || !(await confirmAction({ title: `Remove ${line.name}?`, message: "The line definition will be removed. Run history is kept. Lines with active runs cannot be removed.", confirmLabel: "Remove line", tone: "danger" }))) return;
    try { await productionLinesApi.deleteLine(line.id); addToast({ tone: "success", message: "Line removed. Run history is kept." }); navigate("/lines"); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The line could not be removed."); }
  }
  if (loading) return <div className={styles.page}><p role="status">Loading line…</p></div>;
  if (!line) return <div className={styles.page}><EmptyState title="Line not found" description={error || "This line is not available in the selected project."} icon={<Workflow size={20} />} action={<Button variant="secondary" onClick={() => navigate("/lines")}>Back to lines</Button>} /></div>;
  const shownProject = projects.find((item) => item.project_id === line.project_id)?.name || (line.project_id && line.project_id !== projectId ? line.project_id : projectName);
  const runColumns = runTableColumns({ withLine: false });
  return <div className={styles.page}>
    <PageHeader title={line.name} description={[shownProject, runs[0]?.version_label, `${stages.length} ${stages.length === 1 ? "step" : "steps"}`].filter(Boolean).join(" · ")} primaryAction={<Button onClick={() => { setVars(startRows(line, operations)); setStartOpen(true); }} disabled={!line.enabled} icon={<Play size={16} />}>Start run</Button>} secondaryAction={<div className={styles.actionGroup}><Badge tone={line.enabled ? "success" : "neutral"}>{line.enabled ? "On" : "Switched off"}</Badge><HeldBadge state={line} /><HoldButton state={line} subject="line" busy={busy} error={error} onHold={(reason, includeActive) => changeHold(() => productionLinesApi.holdLine(line.id, reason, includeActive), "Line held.")} onRelease={() => void changeHold(() => productionLinesApi.releaseLine(line.id), "Line released. Its waiting runs go on.")} /><Button variant="secondary" onClick={() => navigate(`/lines?line_id=${encodeURIComponent(line.id)}&edit=1`)}>Edit</Button><details className={styles.moreMenu}><summary>More <ChevronDown size={14} /></summary><div role="menu"><Button variant="danger" role="menuitem" onClick={() => void removeLine()}>Remove line</Button></div></details></div>} />
    {error ? <p className={styles.error} role="alert">{error}</p> : null}
    <HeldBanner state={line} subject="line" />
    <section className={styles.stepper} aria-label="Line stages" tabIndex={0}>{stages.map((stage, index) => {
      const operation = operationIdentity(stage, operations); const Icon = stage.kind === "map" ? Shapes : stage.kind === "for_each" || stage.kind.includes("review") ? ListChecks : stage.kind.includes("choice") ? Circle : stage.kind === "notify" ? Bell : stage.kind === "condition" ? GitBranch : Workflow;
      return <div className={styles.step} data-stage-kind={stage.kind} key={`${stage.id}-${index}`}><div className={styles.stepIcon} data-stage-icon={stage.kind === "map" ? "shape" : stage.kind === "for_each" ? "repeat" : undefined}><Icon size={17} aria-hidden="true" /></div><div className={styles.stepCopy}><span className={styles.stepNumber}>Step {index + 1}</span><strong>{stageTitle(stage)}</strong><small>{stage.kind === "for_each" ? <>{sourceLabel(operation, integrations, stage.kind)} <Badge tone="neutral">×N</Badge></> : sourceLabel(operation, integrations, stage.kind)}</small></div>{index < stages.length - 1 ? <span className={styles.stepConnector} aria-hidden="true" /> : null}</div>;
    })}</section>
    <Tabs label="Line details" tabs={[{ key: "runs", label: "Runs", count: runTotal }, { key: "settings", label: "Settings" }, ...(reportTabAvailable ? [{ key: "trends", label: "Trends" }] : [])]} active={tab} onChange={(next) => { setTab(next); navigate(`${routeForLine(line.id)}?tab=${next}`); }} className={styles.tabs} />
    {tab === "runs" ? <><Table cards columns={runColumns} rows={runs} getRowKey={(run) => run.id} label={`Runs for ${line.name}`} loading={false} empty="No runs for this line yet." onRowClick={(run) => navigate(routeForRun(run.id))} />{runTotal > runs.length ? <div className={styles.loadMore}><Button variant="secondary" onClick={() => navigate(`/runs?line=${encodeURIComponent(line.id)}`)}>All {runTotal} runs</Button></div> : null}{activeRuns.length ? <p className={styles.muted}>{activeRuns.length} run{activeRuns.length === 1 ? " is" : "s are"} active.</p> : null}</> : null}
    {tab === "settings" ? <section className={styles.settingsPanel} aria-label="Line settings"><h2>Line settings</h2><p className={styles.muted}>The line’s saved settings include its name, enabled state, stage definition, and review access.</p><form className={styles.lineSettingsForm} onSubmit={(event) => void saveName(event)}><FormField label="Line name" htmlFor="line-settings-name"><Input id="line-settings-name" value={lineName} onChange={(event) => setLineName(event.target.value)} required maxLength={200} /></FormField><Button type="submit" variant="secondary">Save name</Button></form><FormField label="Who can decide manual review gates?" htmlFor="line-review-access" helpText={reviewBy === "telegram" ? "Telegram only for gate:review stages. Connect a bot and link a reviewer in this project before starting. Dashboard and assistant decisions are blocked for these gates." : "Choose whether manual gate:review stages can be decided in Lynewright or by an authorized assistant. Integration-specific reviews use their declared review flow."}><Select id="line-review-access" value={reviewBy} onChange={(event) => void saveReviewAccess(event.target.value as typeof reviewBy)}><option value="dashboard">Dashboard only</option><option value="dashboard_or_assistant">Dashboard and assistants</option><option value="telegram">Telegram only</option></Select></FormField><dl className={styles.outputValues}><div><dt>Line id</dt><dd><code>{line.id}</code></dd></div><div><dt>Project</dt><dd>{shownProject}</dd></div><div><dt>Stages</dt><dd>{stages.length}</dd></div></dl><Switch label="Enabled" checked={line.enabled} onChange={(enabled) => void toggleEnabled(enabled)} /></section> : null}
    {tab === "trends" && reportTabAvailable ? <p>Line trends are not available yet.</p> : null}
    <Dialog open={startOpen} title="Start a run" description={vars.some((item) => item.needed) ? `${line.name} needs the values below.` : line.inputs?.required.length === 0 ? `${line.name} needs no values. You can start it now.` : `Add values for ${line.name}. Leave a row blank to omit it.`} onClose={() => setStartOpen(false)} footer={<><Button variant="secondary" onClick={() => setStartOpen(false)}>Cancel</Button><Button type="submit" form="line-start-form" busy={busy}>Start run</Button></>}>
      <form id="line-start-form" className={styles.variableForm} onSubmit={(event) => void startRun(event)}>{vars.map((item, index) => <div className={styles.variableRow} key={index}>
        <FormField label="Name" htmlFor={`line-var-name-${index}`}><Input id={`line-var-name-${index}`} value={item.key} onChange={(event) => setVars((current) => current.map((row, i) => i === index ? { ...row, key: event.target.value } : row))} placeholder="input_name" /></FormField>
        <FormField label="Type" htmlFor={`line-var-kind-${index}`}><Select id={`line-var-kind-${index}`} value={item.kind} onChange={(event) => setVars((current) => current.map((row, i) => i === index ? { ...row, kind: event.target.value as VarsRow["kind"], value: event.target.value === "boolean" ? "true" : "" } : row))}><option value="text">Text</option><option value="number">Number</option><option value="boolean">True or false</option><option value="file">File</option></Select></FormField>
        <FormField label="Value" htmlFor={`line-var-value-${index}`}>{item.kind === "boolean" ? <Select id={`line-var-value-${index}`} value={item.value || "true"} onChange={(event) => setVars((current) => current.map((row, i) => i === index ? { ...row, value: event.target.value } : row))}><option value="true">True</option><option value="false">False</option></Select> : item.kind === "file" ? <FileChooser id={`line-var-value-${index}`} label={`File for ${item.key || "this value"}`} projectId={line.project_id || projectId} value={item.value} required onChange={(value) => setVars((current) => current.map((row, i) => i === index ? { ...row, value } : row))} /> : <Input id={`line-var-value-${index}`} type={item.kind === "number" ? "number" : "text"} step={item.kind === "number" ? "any" : undefined} value={item.value} required={item.needed || item.kind === "number"} onChange={(event) => setVars((current) => current.map((row, i) => i === index ? { ...row, value: event.target.value } : row))} />}</FormField>
        <Button variant="ghost" size="sm" onClick={() => setVars((current) => current.filter((_, i) => i !== index))} disabled={vars.length === 1}>Remove</Button>
      </div>)}<Button variant="secondary" size="sm" onClick={() => setVars((current) => [...current, { key: "", value: "", kind: "text" }])}>Add variable</Button>{error ? <p className={styles.error} role="alert">{error}</p> : null}</form>
    </Dialog>
  </div>;
}

const RUN_PAGE = 30;
const RUN_LIMIT = 300;
const RUN_FILTERS = ["running", "waiting", "held", "failed", "done_with_errors", "done", "rejected", "cancelled"];

function runTableColumns({ withLine }: { withLine: boolean }): Array<TableColumn<RunRow>> {
  const status: TableColumn<RunRow> = { key: "status", header: "Status", card: withLine ? "wide" : "title", render: (run) => <span className={styles.actionGroup}><StatusBadge status={run.status} /><HeldBadge state={run} /></span> };
  return [
    status,
    ...(withLine ? [{ key: "line", header: "Line", card: "title", render: (run) => <span className={styles.lineName}><strong>{run.line_name}</strong>{run.version_label ? <small>{run.version_label}</small> : null}</span> } satisfies TableColumn<RunRow>] : []),
    { key: "what", header: "What happened", card: "wide", render: (run) => run.reason ? <span className={styles.lineState}>{run.about ? <small className={styles.muted}>{run.about}</small> : null}<span className={styles.reason}><strong>{run.stage_label}{run.stage_label ? ": " : ""}</strong>{run.reason}</span></span> : ACTIVE.has(run.status) && run.stage_label ? <span className={styles.reason}>{run.status === "waiting" ? "Waiting at" : "Working on"} {run.stage_label}</span> : null },
    { key: "started", header: "Started", render: (run) => <time title={absoluteTime(run.created_at)}>{relativeTime(run.created_at)}</time> },
    { key: "duration", header: "Duration", render: (run) => duration(run.duration_s) },
    { key: "actor", header: "Started by", render: (run) => startedByText(run.started_by) },
  ];
}

export function RunsPage({ projectId, projectName, projectLoading = false, statusFilter = "", lineFilter = "" }: ProductionPageProps & { statusFilter?: string; lineFilter?: string }) {
  const [runs, setRuns] = useState<RunRow[]>([]); const [total, setTotal] = useState(0); const [lines, setLines] = useState<LineRow[]>([]); const [loading, setLoading] = useState(true); const [error, setError] = useState(""); const [status, setStatus] = useState(statusFilter); const [lineId, setLineId] = useState(lineFilter); const [limit, setLimit] = useState(RUN_PAGE);
  const latest = useRef(0);
  const load = useCallback(async (quiet = false) => {
    if (projectLoading || !projectId) { if (!projectLoading) setLoading(false); return; }
    if (!quiet) setLoading(true);
    const mine = ++latest.current;
    try { const response = await attentionApi.runs({ projectId, status, lineId, limit }); if (mine === latest.current) { setRuns(response.items); setTotal(response.total); setError(""); } }
    catch (caught) { if (mine === latest.current) setError(caught instanceof Error ? caught.message : "Runs could not be loaded."); }
    finally { if (mine === latest.current) setLoading(false); }
  }, [projectId, projectLoading, status, lineId, limit]);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => { setStatus(statusFilter); setLineId(lineFilter); }, [statusFilter, lineFilter]);
  useEffect(() => {
    if (projectLoading || !projectId) return undefined;
    let active = true;
    attentionApi.lines(projectId).then((response) => { if (active) setLines(sortLines(response.items)); }).catch(() => undefined);
    return () => { active = false; };
  }, [projectId, projectLoading]);
  const working = runs.some((run) => ACTIVE.has(run.status));
  useEffect(() => {
    if (!working) return undefined;
    let timer = 0;
    const update = () => { if (timer) window.clearInterval(timer); timer = 0; if (!document.hidden) timer = window.setInterval(() => void load(true), 5000); };
    update(); document.addEventListener("visibilitychange", update);
    return () => { document.removeEventListener("visibilitychange", update); if (timer) window.clearInterval(timer); };
  }, [load, working]);
  const updateFilters = (nextStatus: string, nextLine: string) => { setStatus(nextStatus); setLineId(nextLine); setLimit(RUN_PAGE); const params = new URLSearchParams(); if (nextStatus) params.set("status", nextStatus); if (nextLine) params.set("line", nextLine); navigate(`/runs${params.size ? `?${params}` : ""}`); };
  return <div className={styles.page}>
    <PageHeader title="Runs" description={`${projectName} · What ran, and why a run stopped.`} secondaryAction={<Button variant="secondary" onClick={() => void load()} icon={<RefreshCw size={16} />}>Refresh</Button>} />
    <div className={styles.filters}>
      <FormField label="Status" htmlFor="run-status-filter"><Select id="run-status-filter" value={status} onChange={(event) => updateFilters(event.target.value, lineId)}><option value="">All</option>{RUN_FILTERS.map((item) => <option key={item} value={item}>{statusLabel(item)}</option>)}</Select></FormField>
      <FormField label="Line" htmlFor="run-line-filter"><Select id="run-line-filter" value={lineId} onChange={(event) => updateFilters(status, event.target.value)}><option value="">All lines</option>{lineId && !lines.some((line) => line.id === lineId) ? <option value={lineId}>{runs[0] ? lineTitle(runs[0]) : "Selected line"}</option> : null}{lines.map((line) => <option key={line.id} value={line.id}>{lineTitle({ line_name: line.name, version_label: line.version_label })}</option>)}</Select></FormField>
    </div>
    {error ? <p className={styles.error} role="alert">{error}</p> : null}
    {runs.length ? <><p className={styles.count} aria-live="polite">{total > runs.length ? `Newest ${runs.length} of ${total} runs` : `${total} ${total === 1 ? "run" : "runs"}`}</p><Table cards columns={runTableColumns({ withLine: true })} rows={runs} getRowKey={(run) => run.id} label="Production runs" empty="No runs match these filters." onRowClick={(run) => navigate(routeForRun(run.id))} />{total > runs.length && limit < RUN_LIMIT ? <div className={styles.loadMore}><Button variant="secondary" busy={loading} onClick={() => setLimit((count) => Math.min(RUN_LIMIT, count + RUN_PAGE))}>Load more</Button></div> : null}</> : !loading ? <EmptyState title={status || lineId ? "No matching runs" : "No runs yet"} description={status || lineId ? "Adjust the filters to see more runs." : "Start a line to see its progress here."} icon={<Activity size={20} />} /> : <p role="status">Loading runs…</p>}
  </div>;
}

function StageTimeline({ run, line }: { run: ProductionRun; line?: ProductionLine }) {
  const failedStage = run.stages.find((item) => item.status === "failed")?.stage_id;
  const [expanded, setExpanded] = useState<string>(() => failedStage || run.stages.find((item) => item.output && Object.keys(item.output).length)?.stage_id || run.current_stage || run.stages[0]?.stage_id || "");
  // A run can fail while its page is open: show that step then, too.
  useEffect(() => { if (failedStage) setExpanded(failedStage); }, [failedStage]);
  return <ol className={styles.timeline}>{run.stages.length ? run.stages.map((stageRun, index) => {
    const definition = line?.definition.stages.find((stage) => stage.id === stageRun.stage_id); const open = expanded === stageRun.stage_id;
    const runEvents = run.timeline.filter((event) => event.stage_id === stageRun.stage_id);
    const stageDuration = stageRun.duration_s ?? (stageRun.started_at ? Math.max(0, (stageRun.ended_at ?? run.updated_at) - stageRun.started_at) : null);
    return <li className={styles.timelineItem} key={`${stageRun.stage_id}-${index}`}>
      <span className={`${styles.timelineMarker} ${styles[`timelineTone_${statusTone(stageRun.status)}`]}`} aria-hidden="true">{stageRun.status === "done" ? <Check size={14} /> : <Circle size={10} />}</span>
      <div className={styles.timelineCard} data-stage-card>
        <Button variant="ghost" type="button" data-run-control className={styles.timelineToggle} aria-expanded={open} onClick={() => setExpanded(open ? "" : stageRun.stage_id)}><span><strong>{stageTitle(definition ?? { id: stageRun.stage_id, kind: "" })}</strong><small>{stepKindLabel(definition?.kind)}{stageRun.attempts > 1 ? ` · ${stageRun.attempts} attempts` : ""}</small></span><span className={styles.timelineMeta}><StatusBadge status={stageRun.status} /><span>{duration(stageDuration)}</span></span></Button>
        {open ? <div className={styles.timelineDetail} data-stage-expanded-content>{stageRun.error ? <details className={styles.jsonDisclosure}><summary>Technical details of the error</summary><pre>{stageRun.error}</pre></details> : null}{Object.keys(stageRun.output || {}).length ? <OutputViewer output={stageRun.output} /> : <p className={styles.muted}>{stageRun.status === "failed" ? "This step stopped before it had a result." : "This step has no result yet."}</p>}{runEvents.length ? <section className={styles.events}><h3>What happened</h3><ol>{runEvents.map((event) => { const detail = str(event.detail.message ?? event.detail.error); return <li key={event.id}><time title={absoluteTime(event.created_at)}>{relativeTime(event.created_at)}</time><strong>{statusLabel(event.type.replace(/^stage[._]/, "step ").replace(/[._]/g, " "))}</strong>{detail ? <span className={styles.eventDetail} title={detail}>{detail}</span> : null}</li>; })}</ol></section> : null}</div> : null}
      </div>
    </li>;
  }) : <li className={styles.muted}>No step has started.</li>}</ol>;
}

function shortJson(value: unknown): string {
  let summary: string;
  try { summary = JSON.stringify(value) ?? String(value); } catch { summary = String(value); }
  return summary.length > 116 ? `${summary.slice(0, 113)}…` : summary;
}

function itemOutputValue(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : { value };
}

function RunItemsPanel({
  run, line, onRunChange,
}: {
  run: ProductionRun;
  line: ProductionLine;
  onRunChange: (run: ProductionRun) => void;
}) {
  const stages = line.definition.stages.filter((stage) => stage.kind === "for_each");
  const [stageId, setStageId] = useState(stages[0]?.id || "");
  const [filter, setFilter] = useState<"all" | "failed" | "succeeded">("all");
  const [items, setItems] = useState<ProductionStageItems | null>(null);
  const [loadingItems, setLoadingItems] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [retrying, setRetrying] = useState(false);
  const stageRun = run.stages.find((item) => item.stage_id === stageId);
  const active = ACTIVE.has(run.status) && run.current_stage === stageId;
  const load = useCallback(async () => {
    if (!stageId) return;
    try {
      const result = await productionLinesApi.stageItems(run.id, stageId, filter);
      setItems(result); setLoadError("");
    } catch (caught) {
      setLoadError(caught instanceof Error ? caught.message : "Items could not be loaded.");
    } finally { setLoadingItems(false); }
  }, [filter, run.id, stageId]);
  useEffect(() => { setLoadingItems(true); void load(); }, [load]);
  useEffect(() => {
    if (!active) return undefined;
    const timer = window.setInterval(() => { if (!document.hidden) void load(); }, 3000);
    return () => window.clearInterval(timer);
  }, [active, load]);
  useEffect(() => {
    if (!stages.some((stage) => stage.id === stageId)) setStageId(stages[0]?.id || "");
  }, [stageId, stages]);

  async function retryFailed() {
    if (!items || !stageId) return;
    setRetrying(true); setLoadError("");
    try {
      const next = await productionLinesApi.retryFailedItems(run.id, stageId);
      onRunChange(next);
      await load();
    } catch (caught) {
      setLoadError(caught instanceof Error ? caught.message : "Failed items could not be retried.");
    } finally { setRetrying(false); }
  }

  const stageLabel = str(stages.find((stage) => stage.id === stageId)?.label || stageId);
  const processed = items ? items.succeeded + items.failed + items.skipped : 0;
  const retryAvailable = Boolean(items?.failed && stageRun && ["failed", "done_with_errors"].includes(stageRun.status)
    && ["failed", "done_with_errors"].includes(run.status));
  const renderOutput = (item: ProductionStageItems["items"][number]) => item.output == null
    ? <p className={styles.muted}>No output was recorded for this item.</p>
    : <OutputViewer output={itemOutputValue(item.output)} />;

  return <section className={styles.itemsPanel} aria-label="Items">
    <header className={styles.itemsHeader}>
      <div><h2>Items</h2><p className={styles.muted}>{stageLabel} · One operation result per item.</p></div>
      {stages.length > 1 ? <FormField label="Stage" htmlFor="items-stage-filter"><Select id="items-stage-filter" value={stageId} onChange={(event) => setStageId(event.target.value)}>{stages.map((stage) => <option key={stage.id} value={stage.id}>{str(stage.label || stage.id)}</option>)}</Select></FormField> : null}
    </header>
    {items ? <div className={styles.itemsProgress}>
      <progress aria-label={`${stageLabel} item progress`} max={Math.max(items.total, 1)} value={Math.min(processed, items.total)} />
      <span aria-live="polite">{processed} / {items.total} processed</span>
      {items.failed ? <Badge tone="warning">{items.failed} failed</Badge> : null}
    </div> : null}
    <div className={styles.itemsToolbar}>
      <FormField label="Filter items" htmlFor="items-status-filter"><Select id="items-status-filter" value={filter} onChange={(event) => setFilter(event.target.value as typeof filter)}><option value="all">All</option><option value="failed">Failed</option><option value="succeeded">Succeeded</option></Select></FormField>
      <p className={styles.muted} aria-live="polite">{items ? `${items.total} total · ${items.succeeded} succeeded · ${items.failed} failed · ${items.skipped} skipped` : "Loading item counts…"}</p>
      {retryAvailable ? <Button type="button" onClick={() => void retryFailed()} busy={retrying}>Retry failed items</Button> : null}
    </div>
    {loadError ? <div className={styles.itemsError} role="alert"><p>{loadError}</p><Button variant="secondary" type="button" onClick={() => { setLoadingItems(true); void load(); }}>Retry loading items</Button></div> : null}
    {loadingItems && !items ? <p role="status">Loading items…</p> : null}
    {!loadingItems && !loadError && !items?.items.length ? <p className={styles.muted}>{items?.total ? "No items match this filter." : "This stage has no items yet."}</p> : null}
    {items?.items.length ? <>
      <div className={styles.itemsTableWrap}>
        <table className={styles.itemsTable} aria-label={`Items for ${stageLabel}`}>
          <thead><tr><th scope="col">Index</th><th scope="col">Status</th><th scope="col">Input</th><th scope="col">Output</th><th scope="col">Error</th></tr></thead>
          <tbody>{items.items.map((item) => {
            const outputId = `item-output-${item.item_index}`;
            return <tr key={item.item_index}>
              <th scope="row">{item.item_index + 1}</th>
              <td><StatusBadge status={item.status} /></td>
              <td><code className={styles.itemSummary} title={shortJson(item.input)}>{shortJson(item.input)}</code></td>
              <td>{item.output == null ? <span className={styles.muted}>—</span> : <a className={styles.outputLink} href={`#${outputId}`}>View output</a>}</td>
              <td className={styles.itemError}>{item.error || <span className={styles.muted}>—</span>}</td>
            </tr>;
          })}</tbody>
        </table>
      </div>
      <ul className={styles.itemCards} aria-label={`Items for ${stageLabel}`}>
        {items.items.map((item) => {
          const outputId = `item-output-${item.item_index}`;
          return <li key={item.item_index} className={styles.itemCard}>
            <div className={styles.itemCardHeading}><strong>Item {item.item_index + 1}</strong><StatusBadge status={item.status} /></div>
            <span className={styles.itemFieldLabel}>Input</span><code className={styles.itemSummary} title={shortJson(item.input)}>{shortJson(item.input)}</code>
            <span className={styles.itemFieldLabel}>Output</span>{item.output == null ? <span className={styles.muted}>—</span> : <a className={styles.outputLink} href={`#${outputId}`}>View output</a>}
            <span className={styles.itemFieldLabel}>Error</span><span className={styles.itemError}>{item.error || <span className={styles.muted}>—</span>}</span>
          </li>;
        })}
      </ul>
      <section className={styles.itemOutputs} aria-label="Item outputs">
        {items.items.filter((item) => item.output != null).map((item) => {
          const outputId = `item-output-${item.item_index}`;
          return <details className={styles.itemOutput} id={outputId} key={item.item_index}><summary>Output for item {item.item_index + 1}</summary>{renderOutput(item)}</details>;
        })}
      </section>
    </> : null}
  </section>;
}

export function RunDetailPage({ runId, projectName }: ProductionPageProps & { runId: string }) {
  const [run, setRun] = useState<ProductionRun | null>(null); const [facts, setFacts] = useState<RunFacts | null>(null); const [line, setLine] = useState<ProductionLine | undefined>(); const [loading, setLoading] = useState(true); const [error, setError] = useState(""); const [busy, setBusy] = useState(false); const [tab, setTab] = useState(new URLSearchParams(window.location.search).get("tab") || "timeline"); const [continueJson, setContinueJson] = useState("{}"); const [gateChoice, setGateChoice] = useState(""); const [reportTabAvailable] = useState(false); const { addToast } = useToast();
  // What the run is about and why it failed. Without it the page still works, with less explanation.
  const loadFacts = useCallback(async () => { try { setFacts(await attentionApi.run(runId)); } catch { setFacts(null); } }, [runId]);
  const load = useCallback(async () => {
    try {
      const [runData] = await Promise.all([productionLinesApi.run(runId), loadFacts()]);
      setRun(runData); setError("");
    }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Run could not be loaded."); }
    finally { setLoading(false); }
  }, [runId, loadFacts]);
  useEffect(() => { setLoading(true); void load(); }, [load]);
  // The line's definition gives the steps their names. It is read once, and a removed line does not hide the run.
  const lineId = run?.line_id;
  useEffect(() => {
    let active = true; setLine(undefined);
    if (lineId) productionLinesApi.line(lineId).then((found) => { if (active) setLine(found); }).catch(() => undefined);
    return () => { active = false; };
  }, [lineId]);
  useEffect(() => {
    if (!run || !ACTIVE.has(run.status)) return undefined;
    const timer = window.setInterval(() => { if (!document.hidden) void load(); }, 5000);
    return () => window.clearInterval(timer);
  }, [load, run?.status]);
  useEffect(() => { const update = () => setTab(new URLSearchParams(window.location.search).get("tab") || "timeline"); window.addEventListener("popstate", update); window.addEventListener("lynewright:navigate", update); return () => { window.removeEventListener("popstate", update); window.removeEventListener("lynewright:navigate", update); }; }, []);
  async function action(kind: "cancel" | "retry" | "continue", value?: Record<string, unknown>) {
    if (!run) return;
    if (kind === "retry" && facts?.failure?.check_first && !(await confirmAction({ title: "Is the post missing on the account?", message: "This run stopped while it was publishing. If the post is already there, a retry can publish it a second time.", confirmLabel: "It is missing, retry", tone: "danger" }))) return;
    setBusy(true); setError("");
    try {
      const next = kind === "cancel" ? await productionLinesApi.cancel(run.id) : kind === "retry" ? await productionLinesApi.retry(run.id, str(value?.stage_id || run.stages.find((item) => item.status === "failed")?.stage_id)) : await productionLinesApi.continue(run.id, value || {});
      setRun(next); addToast({ tone: "success", message: kind === "cancel" ? "Run cancelled." : kind === "retry" ? "The step is running again." : "Run continued." });
      void loadFacts();
    } catch (caught) { setError(caught instanceof Error ? caught.message : "Run action failed."); }
    finally { setBusy(false); }
  }
  async function changeHold(change: () => Promise<ProductionRun>, message: string) {
    setBusy(true); setError("");
    try { setRun(await change()); addToast({ tone: "success", message }); void loadFacts(); return true; }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The hold could not be changed."); return false; }
    finally { setBusy(false); }
  }
  async function restartRun() {
    if (!run || !(await confirmAction({ title: "Restart this run?", message: "A new run of this line starts from the first step with the same inputs. This run stays as it is.", confirmLabel: "Restart run" }))) return;
    setBusy(true); setError("");
    try { const next = await attentionApi.restart(run.id); addToast({ tone: "success", message: next.held ? "New run created. It waits until the line is released." : "New run started." }); navigate(routeForRun(next.id)); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The run could not be restarted."); }
    finally { setBusy(false); }
  }
  async function archiveRun() {
    if (!run || !(await confirmAction({ title: "Archive this run?", message: "It will leave the Runs list. Its history and review trail remain stored.", confirmLabel: "Archive run", tone: "danger" }))) return;
    setBusy(true);
    try { await productionLinesApi.archiveRun(run.id); addToast({ tone: "success", message: "Run archived." }); navigate("/runs"); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "The run could not be archived."); }
    finally { setBusy(false); }
  }
  if (loading) return <div className={styles.page}><p role="status">Loading run…</p></div>;
  if (!run) return <div className={styles.page}><EmptyState title="Run not found" description={error || "This run is not available in the selected project."} icon={<Activity size={20} />} action={<Button variant="secondary" onClick={() => navigate("/runs")}>Back to runs</Button>} /></div>;
  const failedStage = run.stages.find((stage) => stage.status === "failed"); const active = ACTIVE.has(run.status); const lastOutput = run.stages.reduce<Record<string, unknown>>((memo, stage) => ({ ...memo, [stage.stage_id]: stage.output }), {});
  const currentStage = line?.definition.stages.find((stage) => stage.id === run.current_stage); const gateOutput = object(run.stages.find((stage) => stage.stage_id === run.current_stage)?.output); const gateItems = Array.isArray(gateOutput.items) ? gateOutput.items : [];
  const itemStages = line?.definition.stages.filter((stage) => stage.kind === "for_each") ?? [];
  const openTab = (next: string) => { setTab(next); navigate(`${routeForRun(run.id)}?tab=${next}`); };
  const inChat = currentStage?.kind === "gate:review" && line?.definition.review_by === "telegram";
  return <div className={styles.page}>
    <PageHeader title={facts ? lineTitle(facts) : line?.name || "Run"} description={<>{facts?.project_name || projectName} · Started <time title={absoluteTime(run.created_at)}>{relativeTime(run.created_at)}</time>{facts ? ` by ${facts.started_by.name === "You" ? "you" : startedByText(facts.started_by)}` : ""}</>} primaryAction={<div className={styles.actionGroup}>{active || run.held ? <HoldButton state={run} subject="run" busy={busy} error={error} onHold={(reason) => changeHold(() => productionLinesApi.holdRun(run.id, reason), "Run held.")} onRelease={() => void changeHold(() => productionLinesApi.releaseRun(run.id), "Run released.")} /> : null}{active ? <Button variant="danger" onClick={() => void action("cancel")} busy={busy}>Cancel</Button> : null}{failedStage && !run.held && !facts?.failure ? <Button variant="secondary" onClick={() => void action("retry", { stage_id: failedStage.stage_id })} busy={busy} icon={<RotateCcw size={16} />}>Retry</Button> : null}{!active ? <details className={styles.moreMenu}><summary>More <ChevronDown size={14} /></summary><div role="menu"><Button variant="danger" role="menuitem" onClick={() => void archiveRun()} busy={busy}>Archive</Button></div></details> : null}</div>} />
    {error ? <p className={styles.error} role="alert">{error}</p> : null}
    <div className={styles.runIdentity}><StatusBadge status={run.status} /><HeldBadge state={run} /></div>
    <HeldBanner state={{ ...run, held_by: facts?.held ? facts.held_by : run.held_by }} subject="run" />
    {facts?.failure && ["failed", "done_with_errors"].includes(run.status) ? <RunFailureCard facts={{ ...facts, held: run.held }} busy={busy} onRetry={() => void action("retry", { stage_id: facts.failure?.stage_id })} onRestart={() => void restartRun()} onOpenItems={itemStages.length && run.status === "done_with_errors" ? () => openTab("items") : undefined} /> : null}
    {facts?.stuck ? <Banner tone="warning" title="This run does not move">{facts.stuck.reason} {facts.stuck.next_step}</Banner> : null}
    <Tabs label="Run details" tabs={[{ key: "timeline", label: "Timeline" }, ...(itemStages.length ? [{ key: "items", label: "Items" }] : []), { key: "raw", label: "Raw output" }, ...(reportTabAvailable ? [{ key: "report", label: "Report" }] : [])]} active={tab} onChange={openTab} className={styles.tabs} />
    {tab === "timeline" ? <StageTimeline run={run} line={line} /> : null}
    {tab === "items" && line ? <RunItemsPanel run={run} line={line} onRunChange={(next) => { setRun(next); addToast({ tone: "success", message: "Failed items queued for retry." }); }} /> : null}
    {tab === "raw" ? <section className={styles.rawOutput} aria-label="Run output"><h2>Run output</h2><OutputViewer output={lastOutput} /></section> : null}
    {run.status === "waiting" && currentStage?.kind === "gate:choice" ? <section className={styles.continuePanel} aria-label="Choice gate"><h2>Choose an option</h2><div className={styles.choiceCards} role="radiogroup" aria-label="Run choice">{gateItems.map((raw, index) => { const item = object(raw); const value = str(item.id ?? item.value ?? item.key ?? index); return <label className={`${styles.choiceCard}${gateChoice === value ? ` ${styles.choiceCardSelected}` : ""}`} key={value}><input type="radio" name="run-choice" checked={gateChoice === value} onChange={() => setGateChoice(value)} /><span><strong>{str(item.label ?? item.title ?? item.name) || value}</strong>{str(item.description) ? <small>{str(item.description)}</small> : null}</span></label>; })}</div><Button onClick={() => { const chosen = gateItems.find((raw, index) => str(object(raw).id ?? object(raw).value ?? object(raw).key ?? index) === gateChoice); if (chosen !== undefined) void action("continue", { choice: chosen }); }} disabled={!gateChoice} busy={busy}>Continue</Button></section> : null}
    {run.status === "waiting" && currentStage?.kind === "gate:review" ? inChat ? facts?.waiting ? <TelegramQuestion item={facts.waiting} onReminded={() => void load()} /> : <p className={styles.muted}>Answer this review in the project’s Telegram chat.</p> : <section className={styles.continuePanel}><h2>This run waits for your review</h2><Button onClick={() => navigate(`/reviews?item=${encodeURIComponent(run.id)}`)}>Review now</Button></section> : null}
    {run.status === "waiting" && currentStage && !currentStage.kind.startsWith("gate:") ? <section className={styles.continuePanel}><p className={styles.muted}>This run waits for {object(gateOutput.waiting).kind === "review" ? "a review. Open Reviews to answer it." : "an answer from another system and goes on by itself when it arrives."}</p><details className={styles.jsonDisclosure}><summary>Continue it by hand</summary><div className={styles.continueByHand}><FormField label="Continuation value (JSON object)" htmlFor="run-continue-value"><Textarea id="run-continue-value" rows={4} value={continueJson} onChange={(event) => setContinueJson(event.target.value)} /></FormField><Button variant="secondary" onClick={() => { try { const parsed = JSON.parse(continueJson); if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) void action("continue", parsed); else setError("Continuation value must be a JSON object."); } catch { setError("Enter a valid JSON object to continue."); } }} busy={busy}>Continue</Button></div></details></section> : null}
    <div className={styles.runIdentity}><CopyField label="Run id" value={run.id} /></div>
  </div>;
}

/** One question, as it was asked: a line that asks again later has a new one. */
const questionKey = (item: WaitingItem) => `${item.id}:${item.stage_id}:${item.since}`;

export function ReviewsPage({ itemId = "", area: requestedArea = "" }: { itemId?: string; area?: string }) {
  const { data, error: queueError, loading, refresh } = useAttention();
  const [focusedId, setFocusedId] = useState(itemId); const [run, setRun] = useState<ProductionRun | null>(null); const [error, setError] = useState(""); const [reviewItems, setReviewItems] = useState<ProductionReviewItem[]>([]); const [contentError, setContentError] = useState(""); const [choice, setChoice] = useState(""); const [rejectReason, setRejectReason] = useState(""); const [rejectOpen, setRejectOpen] = useState(false); const [confirmApprove, setConfirmApprove] = useState(false); const [busy, setBusy] = useState(false); const [mobileFocused, setMobileFocused] = useState(Boolean(itemId)); const [area, setArea] = useState(requestedArea || "line"); const { addToast } = useToast();
  const [answered, setAnswered] = useState<ReadonlySet<string>>(new Set()); const [broken, setBroken] = useState<ReadonlySet<string>>(new Set()); const [acknowledged, setAcknowledged] = useState(false); const [reload, setReload] = useState(0);
  useEffect(() => { if (itemId) { setFocusedId(itemId); setMobileFocused(true); } }, [itemId]);
  useEffect(() => { setArea(requestedArea || "line"); }, [requestedArea]);
  const waitingItems = data?.waiting ?? [];
  const queue = useMemo(() => waitingItems.filter((item) => asksYou(item) && item.kind !== "operator" && !answered.has(questionKey(item))), [data, answered]);
  const operatorCount = waitingItems.filter((item) => item.kind === "operator").length;
  const several = (data?.projects.length ?? 0) > 1;
  // The question on screen never changes by itself: a list that refreshes must not put another one under a finger.
  useEffect(() => { if (!focusedId && queue.length) setFocusedId(queue[0].id); }, [queue, focusedId]);
  const focused = queue.find((item) => item.id === focusedId);
  const gone = Boolean(focusedId && !focused && data);
  const focusedKey = focused ? questionKey(focused) : "";
  const runId = focused?.run_id ?? "";
  useEffect(() => { setChoice(""); setRejectReason(""); setRejectOpen(false); setConfirmApprove(false); setBroken(new Set()); setAcknowledged(false); setError(""); setRun(null); setReviewItems([]); }, [focusedKey]);
  useEffect(() => {
    let current = true; setContentError("");
    if (!runId) return () => { current = false; };
    void (async () => {
      try {
        const found = await productionLinesApi.run(runId);
        const output = object(found.stages.find((item) => item.stage_id === found.current_stage)?.output);
        const items = object(output.waiting).kind === "review" ? (await productionLinesApi.reviewItems(runId)).items : [];
        if (current) { setRun(found); setReviewItems(items); }
      } catch (caught) { if (current) setContentError(caught instanceof Error && caught.message ? caught.message : "The content could not be loaded."); }
    })();
    return () => { current = false; };
  }, [runId, focusedKey, reload]);
  // The content belongs to exactly the question on screen, or it is not shown and cannot be answered.
  const asked = run && focused && run.id === focused.run_id && run.status === "waiting" && run.current_stage === focused.stage_id ? run : null;
  const stageOutput = object(asked?.stages.find((item) => item.stage_id === asked.current_stage)?.output); const operationReview = object(stageOutput.waiting).kind === "review";
  const rawReviewItems = Array.isArray(stageOutput.items) ? stageOutput.items.map(object) : [];
  const fromRaw = (item: Record<string, unknown>, index: number): ProductionReviewItem => ({
    ...item,
    id: str(item.id) || String(index),
    label: str(item.label ?? item.title ?? item.name) || `Review item ${index + 1}`,
    title: str(item.title ?? item.label ?? item.name),
    text: str(item.text),
    description: str(item.description ?? item.caption),
    caption: str(item.caption ?? item.description),
    media_previews: Array.isArray(item.media_previews) ? item.media_previews as ProductionReviewItem["media_previews"] : [],
  });
  const reviewQueueItems: ProductionReviewItem[] = operationReview ? reviewItems.map((item, index) => {
    const raw = rawReviewItems.find((candidate) => str(candidate.id) === item.id) ?? {};
    const source = fromRaw({ ...item, ...raw, media_previews: item.media_previews }, index);
    return { ...source, ...item, title: str(raw.title ?? raw.label ?? raw.name ?? item.title ?? item.label), text: str(raw.text ?? item.text), description: str(raw.description ?? raw.caption ?? item.description ?? item.caption), media_previews: item.media_previews };
  }) : rawReviewItems.map(fromRaw);
  const options = Array.isArray(stageOutput.items) ? stageOutput.items : [];
  const readOnly = focused?.answer_in !== "dashboard";
  const canReview = Boolean(asked && !readOnly && focused?.kind === "review" && (!operationReview || reviewQueueItems.length));
  const unseen = broken.size > 0;
  const canApprove = canReview && (!unseen || acknowledged);
  const setMedia = (key: string, available: boolean) => setBroken((current) => {
    if (current.has(key) !== available) return current;
    const next = new Set(current); if (available) next.delete(key); else { next.add(key); setAcknowledged(false); }
    return next;
  });
  const focusAt = (index: number) => { const next = queue[(index + queue.length) % queue.length]; if (next) { setFocusedId(next.id); setMobileFocused(true); } };
  const focusedIndex = queue.findIndex((item) => item.id === focused?.id);
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.altKey || event.ctrlKey || event.metaKey || event.target instanceof HTMLElement && ["INPUT", "TEXTAREA", "SELECT"].includes(event.target.tagName)) return;
      if (!queue.length || area !== "line") return;
      const key = event.key.toLowerCase();
      if (key === "j") { event.preventDefault(); focusAt(focusedIndex + 1); }
      if (key === "k") { event.preventDefault(); focusAt(focusedIndex - 1); }
      if (key === "a" && canApprove) { event.preventDefault(); setConfirmApprove(true); }
      if (key === "r" && canReview) { event.preventDefault(); setRejectOpen(true); window.setTimeout(() => document.getElementById("review-reject-reason")?.focus(), 0); }
    };
    window.addEventListener("keydown", onKey); return () => window.removeEventListener("keydown", onKey);
  }, [queue, focusedIndex, canApprove, canReview, area]);
  const next = () => { setFocusedId(""); setMobileFocused(false); if (itemId) navigate("/reviews"); };
  async function submitDecision(decision: "approved" | "refused") {
    if (!focused || !asked || readOnly) return;
    if (decision === "refused" && !rejectReason.trim()) return;
    if (decision === "approved" && focused.kind === "review" && !canApprove) return;
    setBusy(true); setError("");
    try {
      if (focused.kind === "choice") {
        const chosen = options.find((raw, index) => { const item = object(raw); return str(item.id ?? item.value ?? item.key ?? index) === choice; });
        if (chosen === undefined) throw new Error("Choose an option before continuing.");
        await productionLinesApi.continue(asked.id, { choice: chosen });
      } else {
        const items = reviewQueueItems.map((item) => ({ id: item.id, decision, reason: decision === "refused" ? rejectReason.trim() : "" }));
        if (operationReview) await productionLinesApi.submitReview(asked.id, items);
        else await productionLinesApi.continue(asked.id, { approved: decision === "approved", items });
      }
      addToast({ tone: "success", message: focused.kind === "choice" ? "Choice submitted." : decision === "approved" ? "Review approved." : "Review rejected." });
      setAnswered((current) => new Set(current).add(focusedKey)); next(); void refresh();
    } catch (caught) { setConfirmApprove(false); setError(caught instanceof Error ? caught.message : "The review could not be submitted."); void refresh(); }
    finally { setBusy(false); }
  }
  const tabs = [{ key: "line", label: "Questions", count: queue.length }, { key: "operator", label: "Operator approvals", count: operatorCount }];
  const title = (item: WaitingItem) => item.line_name ? lineTitle(item) : item.title;
  return <div className={styles.page}>
    <PageHeader title="Reviews" description={`Questions that wait for your answer${several ? ", in all projects" : ""}.`} />
    <Tabs label="Review queues" tabs={tabs} active={area} onChange={setArea} className={styles.tabs} />
    {queueError && !data ? <p className={styles.error} role="alert">{queueError}</p> : null}
    {area === "operator" ? <section className={styles.operatorApprovals}><OperatorApprovalsPanel /></section> : loading && !data ? <p role="status">Loading review queue…</p> : queue.length || gone ? <div className={`${styles.reviewLayout}${mobileFocused ? ` ${styles.reviewMobileFocused}` : ""}`}>
      <aside className={styles.reviewQueue} aria-label="Waiting review queue"><h2>Waiting</h2>{queue.map((item) => <Button variant="ghost" type="button" data-run-control className={`${styles.queueItem}${focused?.id === item.id ? ` ${styles.queueItemActive}` : ""}`} key={item.id} aria-current={focused?.id === item.id ? "true" : undefined} onClick={() => { setFocusedId(item.id); setMobileFocused(true); }}>
          <span className={styles.queueThumbPlaceholder}>{item.answer_in === "telegram" || item.kind === "assistant" ? <MessageSquareText size={18} aria-hidden="true" /> : <ImageIcon size={18} aria-hidden="true" />}</span>
          <span className={styles.queueCopy}><strong title={title(item)}>{title(item)}</strong><span className={styles.queueBadge}><Badge tone="warning">{item.answer_in === "telegram" ? "Answer in Telegram" : "Answer here"}</Badge></span>{item.line_name ? <small>{item.title}</small> : null}<small title={absoluteTime(item.since)}>{several ? `${item.project_name} · ` : ""}Asked {relativeTime(item.since)}</small></span>
        </Button>)}</aside>
      <section className={styles.reviewFocus} aria-label="Focused review">
        <div className={styles.mobileReviewTop}><Button variant="ghost" size="sm" icon={<ArrowLeft size={16} />} onClick={() => setMobileFocused(false)}>Queue</Button>{focused ? <span>{focusedIndex + 1} of {queue.length}</span> : null}</div>
        {!focused ? <EmptyState title="This question is closed" description="It was answered or it ended while you were here. Nothing else was changed." icon={<CheckCircle2 size={20} />} action={queue.length ? <Button onClick={() => focusAt(0)}>Next question</Button> : <Button variant="secondary" onClick={next}>Close</Button>} /> : <>
        <div className={styles.reviewFocusHeader}><div><p className={styles.eyebrow}>{focused.kind === "assistant" ? "Asked by an assistant" : focused.kind === "choice" ? "Your choice" : "Your review"}</p><h2>{title(focused)}</h2><KeyValue className={styles.reviewMeta} items={[...(focused.line_name ? [{ label: "Step", value: focused.title }] : []), ...(focused.about ? [{ label: "About", value: focused.about }] : []), ...(several ? [{ label: "Project", value: focused.project_name }] : []), { label: "Waiting since", value: <time title={absoluteTime(focused.since)}>{relativeTime(focused.since)}</time> }, ...(focused.expires_at && !readOnly && focused.kind !== "assistant" ? [{ label: "Closes", value: <time title={absoluteTime(focused.expires_at)}>{relativeTime(focused.expires_at)}</time> }] : [])]} /></div>{focused.run_id ? <Button variant="secondary" size="sm" onClick={() => navigate(routeForRun(focused.run_id))}>Run details</Button> : null}</div>
        {error ? <p className={styles.error} role="alert">{error}</p> : null}
        {focused.kind === "assistant" ? <AssistantQuestion key={focused.id} item={focused} onAnswered={() => { setAnswered((current) => new Set(current).add(focusedKey)); next(); void refresh(); }} onClosed={() => void refresh()} />
          : readOnly ? <TelegramQuestion item={focused} onReminded={() => void refresh()} /> : null}
        {contentError ? <div className={styles.itemsError} role="alert"><p>The content could not be loaded. {contentError}</p><Button variant="secondary" type="button" onClick={() => setReload((count) => count + 1)}>Retry</Button></div> : runId && !run ? <p role="status">Loading the content…</p> : runId && !asked ? <p role="status">This run has moved on. The list is being refreshed.</p> : null}
        {asked && focused.kind === "choice" ? <div className={styles.choiceCards} role="radiogroup" aria-label="Choose an option">{options.map((raw, index) => { const item = object(raw); const id = str(item.id ?? item.value ?? item.key ?? index); return <label className={`${styles.choiceCard}${choice === id ? ` ${styles.choiceCardSelected}` : ""}`} key={id}><input type="radio" name="review-choice" value={id} checked={choice === id} onChange={() => setChoice(id)} /><span><strong>{str(item.label ?? item.title ?? item.name) || id}</strong>{str(item.description) ? <small>{str(item.description)}</small> : null}</span></label>; })}</div> : null}
        {asked && focused.kind === "review" ? <>
          <div className={styles.reviewItems}>{reviewQueueItems.map((item) => <article className={styles.reviewCard} key={item.id}><div className={styles.reviewMedia}>{item.media_previews.map((media, index) => { const key = `${item.id}-${media.media_id}-${index}`; return <TypedMediaPreview key={key} kind={previewKind(media.content_type)} label={media.name || item.label} mime={media.content_type} value={media.url} onAvailable={(available) => setMedia(key, available)} />; })}</div><div><h3>{item.title || item.label}</h3><KeyValue className={styles.reviewItemFields} items={[...(item.text ? [{ label: "Text", value: <span className={styles.preservedText}>{item.text}</span> }] : []), ...((item.description || item.caption) && (item.description || item.caption) !== item.text ? [{ label: "Description", value: <span className={styles.preservedText}>{item.description || item.caption}</span> }] : [])]} /></div></article>)}</div>
          {operationReview && !reviewQueueItems.length ? <p className={styles.error} role="alert">This review has no items to show, so it cannot be answered here. Open the run details.</p> : null}
          {canReview && unseen ? <div className={styles.unseen} role="alert"><p><strong>You have not seen everything.</strong> {broken.size === 1 ? "One preview" : `${broken.size} previews`} could not load. Try again, or confirm that you want to approve without it.</p><Checkbox label="Approve without the missing preview" checked={acknowledged} onChange={(event) => setAcknowledged(event.target.checked)} /></div> : null}
          {rejectOpen ? <div className={styles.rejectEditor}><FormField label="Reason for rejection" htmlFor="review-reject-reason"><Textarea id="review-reject-reason" autoFocus rows={3} value={rejectReason} onChange={(event) => setRejectReason(event.target.value)} placeholder="Required if you reject this review" /></FormField><div className={styles.actionGroup}><Button variant="secondary" onClick={() => { setRejectOpen(false); setRejectReason(""); }}>Cancel</Button><Button variant="danger" onClick={() => void submitDecision("refused")} disabled={!rejectReason.trim()} busy={busy} icon={<XCircle size={16} />}>Confirm rejection</Button></div></div> : null}
        </> : null}
        {!readOnly && asked ? <div className={styles.reviewActions} data-review-actions>
          {focused.kind === "choice" ? <Button onClick={() => void submitDecision("approved")} disabled={!choice} busy={busy}>Continue</Button> : <><Button onClick={() => setConfirmApprove(true)} disabled={!canApprove} busy={busy} icon={<CheckCircle2 size={16} />}>Approve</Button>{!rejectOpen ? <Button variant="danger" onClick={() => setRejectOpen(true)} disabled={!canReview} busy={busy} icon={<XCircle size={16} />}>Reject</Button> : null}</>}
        </div> : null}
        </>}
      </section>
      <Dialog open={confirmApprove && canApprove} title="Approve this review?" description="The run goes on right after your approval." onClose={() => setConfirmApprove(false)} footer={<><Button variant="secondary" onClick={() => setConfirmApprove(false)}>Cancel</Button><Button onClick={() => void submitDecision("approved")} busy={busy}>Approve</Button></>}><p>{focused ? `${title(focused)} · ${focused.title}` : ""}</p></Dialog>
    </div> : <EmptyState title="Nothing to review" description="No question waits for you. You can inspect recent activity in Runs." icon={<ShieldCheck size={20} />} action={<Button variant="secondary" onClick={() => navigate("/runs")}>View runs</Button>} />}
    {queue.length && area === "line" ? <div className={styles.shortcutFooter}>Keyboard shortcuts: <kbd>j</kbd>/<kbd>k</kbd> move · <kbd>a</kbd> approve · <kbd>r</kbd> reject</div> : null}
  </div>;
}
