import { useState, type MouseEvent, type ReactNode } from "react";
import { Activity, AlertTriangle, ArrowRight, CheckCircle2, CircleHelp, FolderKanban, MessageSquareText, PauseCircle, Plug, RefreshCw, ShieldAlert } from "lucide-react";
import { attentionApi, type AttentionOverview, type FailedItem, type HeldItem, type WaitingItem } from "../api/attentionClient";
import { describeApiError } from "../api/client";
import { Badge, Banner, Button, Card, EmptyState, PageHeader, Section, StatusBadge, useToast } from "../components/ui";
import { useAttention } from "../context/AttentionContext";
import { useHealth } from "../context/HealthContext";
import { answerPath, asksYou, countText, linePath, lineTitle, runPath, runsPath } from "../lib/attention";
import { absoluteTime, relativeTime } from "../lib/time";
import { navigate } from "../router";
import type { IntegrationManagementSummary } from "../types";
import { useSystemChecks } from "../useSystemChecks";
import styles from "../components/ui/design-system.module.css";
import overview from "./Overview.module.css";

/** Rows shown before "Show all"; a phone should not scroll past one long list to reach the next. */
const FIRST_ROWS = 5;

function followLink(event: MouseEvent<HTMLAnchorElement>, destination: string) {
  if (event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
    event.preventDefault();
    navigate(destination);
  }
}

function Notice({ icon, title, badge, tone = "warning", destination, action, children, button }: {
  icon: ReactNode; title: string; badge?: ReactNode; tone?: "warning" | "danger" | "neutral"; destination: string; action: string; children: ReactNode; button?: ReactNode;
}) {
  return <li className={overview.attentionCard}>
    <span className={`${overview.noticeIcon} ${overview[`noticeIcon_${tone}`]}`}>{icon}</span>
    <div className={overview.noticeBody}>
      <div className={overview.noticeHeading}><a href={destination} className={overview.noticeLink} onClick={(event) => followLink(event, destination)}><strong>{title}</strong></a>{badge}</div>
      {children}
      <div className={overview.noticeFooter}><span className={overview.noticeAction} aria-hidden="true">{action}<ArrowRight size={15} /></span>{button}</div>
    </div>
  </li>;
}

function NoticeList<T>({ items, label, render }: { items: T[]; label: string; render: (item: T) => ReactNode }) {
  const [all, setAll] = useState(false);
  return <>
    <ul className={overview.attentionList} aria-label={label}>{(all ? items : items.slice(0, FIRST_ROWS)).map(render)}</ul>
    {items.length > FIRST_ROWS ? <Button variant="secondary" size="sm" className={overview.showAll} aria-expanded={all} onClick={() => setAll((value) => !value)}>{all ? "Show fewer" : `Show all ${items.length}`}</Button> : null}
  </>;
}

const when = (seconds: number | null) => seconds === null ? null : <time title={absoluteTime(seconds)}>{relativeTime(seconds)}</time>;

function WaitingNotice({ item, project }: { item: WaitingItem; project: string }) {
  const inChat = item.answer_in === "telegram";
  return <Notice icon={inChat ? <MessageSquareText size={20} aria-hidden="true" /> : <Activity size={20} aria-hidden="true" />} title={item.line_name ? lineTitle(item) : item.title} destination={answerPath(item)}
    badge={<Badge tone={asksYou(item) ? "warning" : "neutral"}>{inChat ? "Answer in Telegram" : asksYou(item) ? "Answer here" : "Waits for another system"}</Badge>}
    tone={asksYou(item) ? "warning" : "neutral"} action={inChat ? "See the question" : asksYou(item) ? "Answer now" : "Open the run"}>
    <p className={overview.description}>{item.line_name ? <strong>{item.title}{item.about ? ": " : ""}</strong> : null}{item.about}</p>
    <p className={overview.facts}>{project ? <span>{project}</span> : null}<span>Asked {when(item.since)}</span>{item.expires_at ? <span>Closes {when(item.expires_at)}</span> : null}{item.chat_state === "not_sent" || item.chat_state === "no_chat" ? <span>Not in Telegram yet</span> : null}</p>
  </Notice>;
}

function FailedNotice({ item, project, onDismiss, busy }: { item: FailedItem; project: string; onDismiss: () => void; busy: boolean }) {
  const partial = item.status === "done_with_errors";
  return <Notice icon={<AlertTriangle size={20} aria-hidden="true" />} title={lineTitle(item)} destination={runPath(item.run_id, item.project_id)} tone={partial || item.expired ? "warning" : "danger"}
    badge={<Badge tone={partial || item.expired ? "warning" : "danger"}>{partial ? "Partly done" : item.expired ? "Not answered in time" : "Failed"}</Badge>} action={partial ? "See the failed part" : "Open and fix"}
    button={<Button variant="ghost" size="sm" className={overview.noticeButton} busy={busy} onClick={onDismiss} aria-label={`Dismiss ${item.line_name}`}>Dismiss</Button>}>
    {item.about ? <p className={overview.facts}>About: {item.about}</p> : null}
    <p className={overview.description}><strong>{item.step}:</strong> {item.reason}</p>
    <p className={overview.description}>{item.next_step}</p>
    <p className={overview.facts}>{project ? <span>{project}</span> : null}<span>{when(item.failed_at)}</span>{item.published ? <span>Published? {item.published}</span> : null}{item.running_again ? <span>A new run is working now</span> : null}</p>
  </Notice>;
}

function HeldNotice({ item, project }: { item: HeldItem; project: string }) {
  return <Notice icon={<PauseCircle size={20} aria-hidden="true" />} title={lineTitle(item)} tone="neutral" badge={<Badge tone="warning">{item.kind === "line" ? "Line on hold" : "Run on hold"}</Badge>}
    destination={item.kind === "line" ? linePath(item.line_id, item.project_id) : runPath(item.run_id, item.project_id)} action="Open to release">
    <p className={overview.description}>{item.reason}</p>
    <p className={overview.facts}>{project ? <span>{project}</span> : null}<span>{item.automatic ? "Held automatically" : item.held_by ? `Held by ${item.held_by === "You" ? "you" : item.held_by}` : "Held"} {when(item.held_at)}</span></p>
  </Notice>;
}

function headline(data: AttentionOverview) {
  const { waiting, failed, partial, held } = data.totals;
  const parts = [waiting ? `${countText(waiting, "question")} ${waiting === 1 ? "waits" : "wait"} for your answer` : "", failed ? `${countText(failed, "line")} failed` : "",
    partial ? `${countText(partial, "line")} finished only partly` : "", held ? `${held} on hold` : ""].filter(Boolean);
  return { parts, urgent: failed > 0 };
}

/** Names of the affected integrations, and where to look at them. */
function checkTarget(items: IntegrationManagementSummary[], section: string) {
  const one = items.length === 1; const names = items.slice(0, 2).map((item) => item.integration.name).join(", ");
  return { affected: items.length > 2 ? `${names} and ${items.length - 2} more` : names, destination: one ? `/integrations/${encodeURIComponent(items[0].integration.id)}/${section}` : "/integrations" };
}

/** `healthCard` is the place for the card of the health service: first thing on the page, above everything else. */
export default function Overview({ healthCard = null }: { healthCard?: ReactNode }) {
  const { data, error, loading, refresh } = useAttention();
  const checks = useSystemChecks();
  const unwell = Boolean(useHealth().data?.needs_you.length);
  const { addToast } = useToast();
  const [busy, setBusy] = useState("");
  const disconnected = checks.items.filter((item) => (item.availability.execution_plane === "container" || item.integration.execution_plane === "container") && item.availability.runner_status !== "connected");
  const drifted = checks.items.filter((item) => item.provenance?.status === "catalogue_drift");
  const systemRows = [
    ...(disconnected.length ? [{ label: "Runner connection needed", items: disconnected, description: "No connected runner is reported. Review the connection before using these integrations.", action: disconnected.length === 1 ? "Review connection" : "View integrations", ...checkTarget(disconnected, "runner"), icon: <Plug size={20} aria-hidden="true" /> }] : []),
    ...(drifted.length ? [{ label: "Catalogue changes need review", items: drifted, description: "The catalogue entry or its verification details have changed since installation. Review the source details.", action: drifted.length === 1 ? "Review integration" : "View integrations", ...checkTarget(drifted, "overview"), icon: <ShieldAlert size={20} aria-hidden="true" /> }] : []),
  ];
  const several = (data?.projects.length ?? 0) > 1;
  const project = (item: { project_name: string }) => several ? item.project_name : "";
  const state = data ? headline(data) : null;
  const quiet = Boolean(data && !state?.parts.length);
  const waits = data?.waiting ?? [];

  async function dismiss(item: FailedItem) {
    setBusy(item.run_id);
    try { await attentionApi.dismiss(item.run_id); await refresh(); addToast({ tone: "success", message: "Dismissed. It comes back if it fails again." }); }
    catch (caught) { addToast({ tone: "danger", message: describeApiError(caught, "It could not be dismissed.") }); }
    finally { setBusy(""); }
  }

  return <div className={styles.dashboardPage}>
    <PageHeader className={overview.header} title="Overview" description={several ? "All projects: what waits for you, what failed and why." : "What waits for you, what failed and why."} secondaryAction={<Button variant="secondary" icon={<RefreshCw size={16} />} onClick={() => void refresh()}>Refresh</Button>} />
    {healthCard}
    {loading && !data ? <p role="status">Checking current work…</p> : null}
    {error ? <Banner tone="danger" title={data ? "Not up to date" : "The overview could not be loaded"}>{data ? <>This page shows the state from {relativeTime(data.generated_at)}. </> : null}{error} <Button variant="secondary" size="sm" onClick={() => void refresh()}>Try again</Button></Banner> : null}
    {data && !quiet ? <Banner tone={state?.urgent ? "danger" : "warning"} title={`${state?.parts.join(", ")}.`}>{several ? "Across all your projects. " : ""}Tap an item to act on it.</Banner> : null}
    {quiet && !systemRows.length && !unwell ? <Card className={overview.clear}><EmptyState title="Nothing needs attention" description={checks.loading ? "No question waits for you and no line is failing. Connections are still being checked." : checks.error ? "No question waits for you and no line is failing. Connections could not be checked." : "No question waits for you, no line is failing and every connection works."} icon={<CheckCircle2 size={20} />} /></Card> : null}

    {waits.length ? <Section title="Waiting for you" className={styles.overviewAttentionSection}>
      <NoticeList items={waits} label="Waiting for you" render={(item) => <WaitingNotice key={`${item.kind}-${item.id}`} item={item} project={project(item)} />} />
    </Section> : null}
    {data?.failed.length ? <Section title="Failed" description="Lines whose newest finished run failed. A later success clears it." className={styles.overviewAttentionSection}>
      <NoticeList items={data.failed} label="Failed lines" render={(item) => <FailedNotice key={item.run_id} item={item} project={project(item)} busy={busy === item.run_id} onDismiss={() => void dismiss(item)} />} />
    </Section> : null}
    {data?.held.length ? <Section title="On hold" className={styles.overviewAttentionSection}>
      <NoticeList items={data.held} label="On hold" render={(item) => <HeldNotice key={`${item.kind}-${item.run_id || item.line_id}`} item={item} project={project(item)} />} />
    </Section> : null}
    {systemRows.length || checks.error ? <Section title="Connections" className={styles.overviewAttentionSection}>
      <ul className={overview.attentionList} aria-label="Items needing attention">
        {systemRows.map((row) => <Notice key={row.label} icon={row.icon} title={row.label} badge={<Badge tone="warning">{countText(row.items.length, "integration")}</Badge>} destination={row.destination} action={row.action}><p className={overview.description}>{row.description}</p><p className={overview.facts}>Affected: {row.affected}</p></Notice>)}
        {checks.error ? <Notice icon={<CircleHelp size={20} aria-hidden="true" />} title="Integration status unavailable" tone="neutral" badge={<Badge tone="neutral">Unavailable</Badge>} destination="/integrations" action="Open integrations"><p className={overview.description}>Connection and catalogue checks could not be loaded. Open integrations to try again.</p></Notice> : null}
      </ul>
    </Section> : null}

    {data ? <>
      <div className={styles.overviewKpis} aria-label="Production summary">
        {[["Lines", data.totals.lines], ["Runs today", data.totals.runs_today], ["Running now", data.totals.running], ["On hold", data.totals.held]].map(([label, value]) => <Card key={label} padded className={styles.overviewKpi}><span className={styles.overviewKpiLabel}>{label}</span><strong className={styles.overviewKpiValue}>{value}</strong></Card>)}
      </div>
      {several ? <Section title="Projects" className={styles.overviewAttentionSection}>
        <ul className={styles.overviewRecentRuns} aria-label="Projects">{[...data.projects].sort((a, b) => (b.last_activity_at ?? 0) - (a.last_activity_at ?? 0)).map((item) => {
          const destination = runsPath({ project: item.project_id });
          return <li key={item.project_id}><a href={destination} className={`${styles.overviewAttentionRow} ${overview.recentRun} ${overview.projectRow}`} onClick={(event) => followLink(event, destination)}>
            <FolderKanban size={18} aria-hidden="true" className={styles.overviewAttentionIcon} /><strong>{item.name}</strong>
            {item.waiting ? <Badge tone="warning">{item.waiting} waiting</Badge> : null}{item.failed ? <Badge tone="danger">{item.failed} failed</Badge> : null}{item.held ? <Badge tone="neutral">{item.held} on hold</Badge> : null}
            <time title={absoluteTime(item.last_activity_at)}>{item.last_activity_at ? relativeTime(item.last_activity_at) : "No runs yet"}</time>
          </a></li>;
        })}</ul>
      </Section> : null}
      <Section title="Recent runs" className={styles.overviewAttentionSection}>
        {data.recent.length ? <ol className={styles.overviewRecentRuns} aria-label="Recent runs">{data.recent.map((run) => {
          const destination = runPath(run.id, run.project_id);
          return <li key={run.id}><a href={destination} className={`${styles.overviewAttentionRow} ${overview.recentRun}`} onClick={(event) => followLink(event, destination)}><StatusBadge status={run.status} /><strong>{lineTitle(run)}</strong><time title={absoluteTime(run.created_at)}>{relativeTime(run.created_at)}</time></a></li>;
        })}</ol> : <EmptyState title="No runs yet" description="Start a line to see its recent activity here." icon={<Activity size={20} />} action={<Button variant="secondary" onClick={() => navigate("/lines")}>View lines</Button>} />}
      </Section>
      {data.hidden.dismissed || data.hidden.older || data.hidden.off ? <p className={overview.footnote}>Not shown here: {[
        data.hidden.dismissed ? `${countText(data.hidden.dismissed, "failure")} you dismissed` : "", data.hidden.older ? `${countText(data.hidden.older, "failure")} older than ${data.hidden.failure_days} days` : "",
        data.hidden.off ? `${countText(data.hidden.off, "failure")} on switched-off lines` : ""].filter(Boolean).join(", ")}. They stay in <a href={runsPath({ status: "failed" })} onClick={(event) => followLink(event, runsPath({ status: "failed" }))}>Runs</a>.</p> : null}
    </> : null}
  </div>;
}
