import { Button, Dialog, Table } from "../ui";
import { useCallback, useEffect, useState } from "react";
import { useProject } from "../../context/ProjectContext";
import { describeApiError } from "../../api/client";
import { operatorApi } from "../../api/operatorClient";
import type {
  OperatorAutomation, OperatorAutomationClause, OperatorAutomationFiring, OperatorAutomationGuard, OperatorAutomationMetric,
} from "../../types";
import { productionLinesApi, type ProductionLine } from "../../api/productionLinesClient";
import { Badge, type BadgeTone } from "../ui";
import { formatWhen } from "./shared";
import { confirmAction } from "../../context/ConfirmContext";

const TRIGGER_TYPES = ["schedule", "event", "condition"] as const;
type TriggerType = (typeof TRIGGER_TYPES)[number];

const SCHEDULE_KINDS = ["daily", "weekly", "interval"] as const;
type ScheduleKind = (typeof SCHEDULE_KINDS)[number];

const DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"] as const;

/** Exactly the operators the backend condition validator accepts. */
const CONDITION_OPERATORS = ["eq", "neq", "gt", "gte", "lt", "lte", "in", "changed", "percent_change_gt"] as const;

/** Operators for checks that do not compare with an earlier reading (event filters, guards, decider). */
const PLAIN_OPERATORS = ["eq", "neq", "gt", "gte", "lt", "lte", "in"] as const;

const MAX_INTERVAL_MINUTES = 7 * 24 * 60; // backend cap: 7 days in seconds

/** Placeholders the backend fills in when a scheduled line fires (anything else is refused on save). */
const LINE_PLACEHOLDERS = ["{{due_date}}", "{{due_at}}", "{{triggered_at}}"] as const;

/** What a production line run reports; each becomes an event an automation can react to. */
const LINE_EVENTS = [
  ["line.run.done", "finishes successfully"],
  ["line.run.failed", "fails"],
  ["line.run.started", "starts"],
  ["line.run.waiting", "waits for a review"],
  ["line.run.done_with_errors", "finishes with errors"],
  ["line.run.rejected", "is rejected in review"],
  ["line.run.cancelled", "is cancelled"],
] as const;

const WHERE_PATH = /^(type|project_id|payload(\.[A-Za-z0-9_-]{1,64}){1,6})$/;
const DECIDE_PATH = /^(status|vars(\.[A-Za-z0-9_-]{1,64}){1,6}|stages\.[A-Za-z0-9_-]{1,64}\.(status|output(\.[A-Za-z0-9_-]{1,64}){1,6}))$/;
const FIRING_TONES: Record<string, BadgeTone> = {
  dispatched: "success", failed: "danger", waiting_busy: "warning", deciding: "info",
};

type ActionKind = "line" | "objective";

function timezoneOptions(): string[] {
  try {
    const supported = (Intl as unknown as { supportedValuesOf?: (key: string) => string[] }).supportedValuesOf;
    if (supported) return supported("timeZone");
  } catch { /* older browsers: free text only */ }
  return ["UTC", "Europe/London", "Europe/Paris", "America/New_York", "Asia/Tokyo"];
}

function defaultTimezone(): string {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; }
  catch { return "UTC"; }
}

type ClauseDraft = {
  group: "all" | "any";
  metric: string;
  /** metric_args.line_id, for the line.* metrics. */
  lineId: string;
  /** Any other metric_args, as JSON text. */
  argsText: string;
  op: string;
  value: string;
  /** Clause settings this form has no field for; kept as saved. */
  extras: Record<string, unknown>;
};

type WhereDraft = { path: string; op: string; value: string };

function emptyClause(group: "all" | "any" = "all", op = "gt"): ClauseDraft {
  return { group, metric: "", lineId: "", argsText: "", op, value: "", extras: {} };
}

/** "3" -> 3, "true" -> true, "a, b" with the in operator -> ["a", "b"]; anything else stays text. */
function parseValue(raw: string, op: string): unknown {
  const text = raw.trim();
  if (op === "in") return text.split(",").map((item) => parseValue(item, "eq")).filter((item) => item !== "");
  if (text === "true") return true;
  if (text === "false") return false;
  const asNumber = Number(text);
  return text !== "" && !Number.isNaN(asNumber) ? asNumber : text;
}

function showValue(value: unknown): string {
  if (value === undefined || value === null) return "";
  return Array.isArray(value) ? value.map(String).join(", ") : String(value);
}

function parseArgs(text: string): Record<string, unknown> | null {
  if (!text.trim()) return {};
  try {
    const parsed: unknown = JSON.parse(text);
    return parsed && typeof parsed === "object" && !Array.isArray(parsed) ? parsed as Record<string, unknown> : null;
  } catch { return null; }
}

function buildClauses(clauses: ClauseDraft[]): { all: OperatorAutomationClause[]; any?: OperatorAutomationClause[] } {
  const built: { all: OperatorAutomationClause[]; any: OperatorAutomationClause[] } = { all: [], any: [] };
  for (const clause of clauses) {
    if (!clause.metric.trim()) continue;
    const args = { ...(parseArgs(clause.argsText) ?? {}), ...(clause.lineId ? { line_id: clause.lineId } : {}) };
    const entry: OperatorAutomationClause = { ...clause.extras, metric: clause.metric.trim(), op: clause.op };
    if (clause.value.trim() !== "" || !["changed"].includes(clause.op)) entry.value = parseValue(clause.value, clause.op);
    if (Object.keys(args).length) entry.metric_args = args;
    built[clause.group].push(entry);
  }
  return built.any.length ? built : { all: built.all };
}

function parseClauses(spec: unknown): ClauseDraft[] {
  const source = (spec ?? {}) as { all?: OperatorAutomationClause[]; any?: OperatorAutomationClause[] };
  const drafts: ClauseDraft[] = [];
  for (const group of ["all", "any"] as const) {
    for (const clause of Array.isArray(source[group]) ? source[group] ?? [] : []) {
      const { metric, op, value, metric_args, ...extras } = clause;
      const { line_id, ...otherArgs } = (metric_args ?? {}) as Record<string, unknown>;
      drafts.push({
        group, metric: String(metric ?? ""), lineId: line_id ? String(line_id) : "",
        argsText: Object.keys(otherArgs).length ? JSON.stringify(otherArgs) : "",
        op: String(op ?? "eq"), value: showValue(value), extras,
      });
    }
  }
  return drafts;
}

function buildGuard(form: AutomationForm): OperatorAutomationGuard | null {
  const guard: OperatorAutomationGuard = {};
  const conditions = buildClauses(form.guardClauses);
  if (conditions.all.length || conditions.any?.length) guard.conditions = conditions;
  if (form.deciderOn) {
    guard.decide = {
      line_id: form.deciderLineId,
      payload: JSON.parse(form.deciderPayloadText || "{}") as Record<string, unknown>,
      path: form.deciderPath.trim(),
      op: form.deciderOp,
      value: parseValue(form.deciderValue, form.deciderOp),
      timeout_seconds: Math.max(1, form.deciderTimeoutMinutes) * 60,
    };
  }
  return guard.conditions || guard.decide ? guard : null;
}

function describeGuard(guard: OperatorAutomationGuard | null | undefined): string {
  if (!guard) return "";
  const checks = (guard.conditions?.all?.length ?? 0) + (guard.conditions?.any?.length ?? 0);
  return [checks ? `${checks} check(s)` : "", guard.decide ? `asks line ${guard.decide.line_id} first` : ""]
    .filter(Boolean).join(" · ");
}

type AutomationForm = {
  name: string;
  triggerType: TriggerType;
  scheduleKind: ScheduleKind;
  time: string;
  timezone: string;
  days: string[];
  intervalMinutes: number;
  patternsText: string;
  whereClauses: WhereDraft[];
  maxChainDepth: number;
  clauses: ClauseDraft[];
  guardClauses: ClauseDraft[];
  deciderOn: boolean;
  deciderLineId: string;
  deciderPayloadText: string;
  deciderPath: string;
  deciderOp: string;
  deciderValue: string;
  deciderTimeoutMinutes: number;
  objectiveTitle: string;
  objectiveTemplate: string;
  actionKind: ActionKind;
  lineId: string;
  payloadText: string;
  cooldownMinutes: number;
  limitToProject: boolean;
  enabled: boolean;
};

function emptyForm(projectId: string): AutomationForm {
  return {
    name: "",
    triggerType: "schedule",
    scheduleKind: "daily",
    time: "09:00",
    timezone: defaultTimezone(),
    days: ["mon", "tue", "wed", "thu", "fri"],
    intervalMinutes: 60,
    patternsText: "",
    whereClauses: [],
    maxChainDepth: 3,
    clauses: [emptyClause()],
    guardClauses: [],
    deciderOn: false,
    deciderLineId: "",
    deciderPayloadText: "{}",
    deciderPath: "",
    deciderOp: "eq",
    deciderValue: "true",
    deciderTimeoutMinutes: 15,
    objectiveTitle: "",
    objectiveTemplate: "",
    actionKind: "line",
    lineId: "",
    payloadText: '{\n  "topic_key": "daily-{{due_date}}"\n}',
    cooldownMinutes: 0,
    limitToProject: Boolean(projectId),
    enabled: true,
  };
}

function buildTriggerConfig(form: AutomationForm): Record<string, unknown> {
  if (form.triggerType === "schedule") {
    if (form.scheduleKind === "interval") {
      return { kind: "interval", interval_seconds: Math.max(1, form.intervalMinutes) * 60 };
    }
    if (form.scheduleKind === "weekly") {
      return { kind: "weekly", days: form.days, time: form.time, timezone: form.timezone };
    }
    return { kind: "daily", time: form.time, timezone: form.timezone };
  }
  if (form.triggerType === "event") {
    const where = form.whereClauses
      .filter((clause) => clause.path.trim())
      .map((clause) => ({ path: clause.path.trim(), op: clause.op, value: parseValue(clause.value, clause.op) }));
    return {
      patterns: form.patternsText.split("\n").map((line) => line.trim()).filter(Boolean).slice(0, 8),
      ...(where.length ? { where } : {}),
      ...(form.maxChainDepth !== 3 ? { max_chain_depth: form.maxChainDepth } : {}),
    };
  }
  return buildClauses(form.clauses);
}

function parseForm(automation: OperatorAutomation): AutomationForm {
  const config = (automation.trigger_config ?? {}) as Record<string, unknown>;
  const schedule = "kind" in config ? config : null;
  const kind = schedule ? String(config.kind) : "";
  const clauses = automation.trigger_type === "condition" ? parseClauses(config) : [];
  const patterns = Array.isArray(config.patterns) ? (config.patterns as string[]) : [];
  const where = Array.isArray(config.where) ? (config.where as Array<{ path?: string; op?: string; value?: unknown }>) : [];
  const decide = automation.guard?.decide;
  return {
    name: automation.name,
    triggerType: (TRIGGER_TYPES.includes(automation.trigger_type as TriggerType)
      ? automation.trigger_type : "schedule") as TriggerType,
    scheduleKind: (SCHEDULE_KINDS.includes(kind as ScheduleKind) ? kind : "daily") as ScheduleKind,
    time: schedule && "time" in config ? String(config.time) : "09:00",
    timezone: schedule && "timezone" in config ? String(config.timezone) : defaultTimezone(),
    days: schedule && Array.isArray(config.days) ? (config.days as string[]) : ["mon", "wed", "fri"],
    intervalMinutes: Math.max(1, Math.round(Number(schedule && "interval_seconds" in config ? Number(config.interval_seconds) : 3600) / 60)),
    patternsText: patterns.join("\n"),
    whereClauses: where.map((clause) => ({
      path: String(clause.path ?? ""), op: String(clause.op ?? "eq"), value: showValue(clause.value),
    })),
    maxChainDepth: Number(config.max_chain_depth) || 3,
    clauses: clauses.length ? clauses : [emptyClause()],
    guardClauses: parseClauses(automation.guard?.conditions),
    deciderOn: Boolean(decide),
    deciderLineId: decide?.line_id ?? "",
    deciderPayloadText: JSON.stringify(decide?.payload ?? {}, null, 2),
    deciderPath: decide?.path ?? "",
    deciderOp: decide?.op ?? "eq",
    deciderValue: decide ? showValue(decide.value ?? true) : "true",
    deciderTimeoutMinutes: Math.max(1, Math.round((decide?.timeout_seconds ?? 900) / 60)),
    objectiveTitle: automation.objective_title ?? "",
    objectiveTemplate: automation.objective_template ?? "",
    actionKind: automation.action?.line_id ? "line" : "objective",
    lineId: automation.action?.line_id ?? "",
    payloadText: JSON.stringify(automation.action?.payload ?? {}, null, 2),
    cooldownMinutes: Math.round((automation.cooldown_seconds ?? 0) / 60),
    limitToProject: Boolean(automation.project_id),
    enabled: automation.enabled,
  };
}

function describeTrigger(automation: OperatorAutomation): string {
  const config = (automation.trigger_config ?? {}) as Record<string, unknown>;
  if ("kind" in config) {
    if (config.kind === "daily") return `daily at ${config.time} (${config.timezone})`;
    if (config.kind === "weekly") return `weekly on ${(config.days as string[]).join(", ")} at ${config.time} (${config.timezone})`;
    if (config.kind === "interval") return `every ${Math.round(Number(config.interval_seconds) / 60)} min`;
  }
  if ("patterns" in config) {
    const filters = Array.isArray(config.where) ? config.where.length : 0;
    return `events matching ${(config.patterns as string[]).join(", ")}${filters ? ` (${filters} filter(s))` : ""}`;
  }
  if ("all" in config || "any" in config) {
    const count = ((config.all as unknown[] | undefined)?.length ?? 0) + ((config.any as unknown[] | undefined)?.length ?? 0);
    return `${count} condition clause(s)`;
  }
  return automation.trigger_type;
}

export function OperatorAutomationPanel() {
  const { projectId, loading: projectLoading } = useProject();
  const [automations, setAutomations] = useState<OperatorAutomation[] | null>(null);
  const [loadError, setLoadError] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [error, setError] = useState("");
  const [editingId, setEditingId] = useState<string | null>(null);
  const [form, setForm] = useState<AutomationForm>(() => emptyForm(projectId));
  const [lines, setLines] = useState<ProductionLine[]>([]);
  const [firings, setFirings] = useState<OperatorAutomationFiring[] | null>(null);
  const [timezones] = useState(timezoneOptions);
  const [metrics, setMetrics] = useState<OperatorAutomationMetric[]>([]);
  const [quickLine, setQuickLine] = useState("");
  const [quickEvent, setQuickEvent] = useState<string>(LINE_EVENTS[0][0]);

  const load = useCallback(async () => {
    if (projectLoading || !projectId) {
      setAutomations([]);
      setLoadError("");
      return;
    }
    try {
      setAutomations(await operatorApi.listAutomations(projectId));
      setLoadError("");
    } catch (caught) {
      setAutomations(null);
      setLoadError(describeApiError(caught, "Could not load automations."));
    }
  }, [projectId, projectLoading]);

  useEffect(() => { void load(); }, [load]);

  useEffect(() => {
    if (projectLoading || !projectId) { setLines([]); return; }
    productionLinesApi.lines(projectId)
      .then((payload) => setLines(payload.items ?? []))
      .catch(() => setLines([]));
  }, [projectId, projectLoading]);

  useEffect(() => {
    operatorApi.automationMetrics().then(setMetrics).catch(() => setMetrics([]));
  }, []);

  useEffect(() => {
    setFirings(null);
    if (!editingId) return;
    let cancelled = false;
    operatorApi.listAutomationFirings(editingId, 10)
      .then((items) => { if (!cancelled) setFirings(items); })
      .catch(() => { if (!cancelled) setFirings([]); });
    return () => { cancelled = true; };
  }, [editingId]);

  const lineName = (lineId: string) => lines.find((line) => line.id === lineId)?.name ?? lineId;

  // Same reason as the profile composer: an empty automations list still
  // rendered the whole trigger/schedule/objective form, which is most of this
  // panel's height and none of its use before the Operator itself exists.
  const [composerOpen, setComposerOpen] = useState(false);

  function reset() {
    setComposerOpen(false);
    setEditingId(null);
    setForm(emptyForm(projectId));
  }

  function beginCreate() {
    setComposerOpen(true);
    setEditingId(null);
    setForm(emptyForm(projectId));
    setError("");
    setMessage("");
  }

  async function save() {
    const validation = validate(form);
    if (validation) { setError(validation); return; }
    setBusy(true); setError(""); setMessage("");
    try {
      const isLine = form.actionKind === "line";
      const payload = {
        name: form.name.trim(),
        trigger_type: form.triggerType,
        trigger_config: buildTriggerConfig(form),
        objective_template: isLine ? "" : form.objectiveTemplate,
        action: isLine ? { line_id: form.lineId, payload: JSON.parse(form.payloadText || "{}") as Record<string, unknown> } : null,
        guard: buildGuard(form),
        objective_title: form.objectiveTitle.trim(),
        project_id: form.limitToProject && projectId ? projectId : null,
        cooldown_seconds: Math.max(0, form.cooldownMinutes) * 60,
        enabled: form.enabled,
      };
      if (editingId) await operatorApi.updateAutomation(editingId, payload);
      else await operatorApi.createAutomation(payload);
      await load();
      setMessage(editingId ? "Automation saved." : "Automation created.");
      reset();
    } catch (caught) {
      setError(describeApiError(caught, "Could not save this automation."));
    } finally {
      setBusy(false);
    }
  }

  async function toggleEnabled(automation: OperatorAutomation) {
    setBusy(true); setError(""); setMessage("");
    try {
      await operatorApi.updateAutomation(automation.id, { enabled: !automation.enabled });
      await load();
    } catch (caught) {
      setError(describeApiError(caught, "Could not change this automation."));
    } finally {
      setBusy(false);
    }
  }

  async function remove(automation: OperatorAutomation) {
    if (!(await confirmAction({
      title: `Delete the "${automation.name}" automation?`,
      message: "It stops running immediately.",
      confirmLabel: "Delete automation",
      tone: "danger",
    }))) return;
    setBusy(true); setError(""); setMessage("");
    try {
      await operatorApi.deleteAutomation(automation.id);
      if (editingId === automation.id) reset();
      await load();
    } catch (caught) {
      setError(describeApiError(caught, "Could not delete this automation."));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel">
      <div className="panel-header">
        <div>
          <h3>Operator automations</h3>
          <p>Production lines or Operator objectives that fire on a schedule, an event, or a metric condition — without anyone opening Lynewright.</p>
        </div>
        <Button variant="secondary" type="button" onClick={() => void load()} disabled={busy}>Refresh</Button>
      </div>

      {message ? <p className="status-message" role="status">{message}</p> : null}
      {error ? <p className="error-message" role="alert">{error}</p> : null}
      {loadError ? <p className="error-message" role="alert">{loadError}</p> : null}
      {automations === null && !loadError ? <p className="muted-text">Loading automations…</p> : null}
      {automations !== null && automations.length === 0 ? (
        <p className="muted-text" role="status">No automations yet — manual runs need none.</p>
      ) : null}

      {!composerOpen ? (
        <div className="action-group">
          <Button variant="secondary" type="button" disabled={busy} onClick={beginCreate}>Add an automation</Button>
        </div>
      ) : null}

      {automations !== null && automations.length > 0 ? (
        <Table label="Operator automations" rows={automations} getRowKey={(automation) => automation.id} columns={[
          { key: "name", header: "Automation", render: (automation) => <><strong>{automation.name}</strong><small className="muted-text">{automation.action?.line_id ? `Runs line ${lineName(automation.action.line_id)}` : automation.objective_title || describeTrigger(automation)}{describeGuard(automation.guard) ? ` · only if: ${describeGuard(automation.guard)}` : ""}</small></> },
          { key: "trigger", header: "Trigger", render: (automation) => describeTrigger(automation) },
          { key: "schedule", header: "Next / last run", render: (automation) => automation.next_due_at_epoch ? `Next ${formatWhen(automation.next_due_at_epoch)}` : automation.last_triggered_at ? `Last ${formatWhen(automation.last_triggered_at)}` : "Not run yet" },
          { key: "status", header: "Status", render: (automation) => <Badge tone={automation.enabled ? "positive" : "neutral"}>{automation.enabled ? "Enabled" : "Paused"}</Badge> },
        ]} rowActions={(automation) => <div className="action-group"><Button size="sm" variant="secondary" disabled={busy} onClick={() => void toggleEnabled(automation)}>{automation.enabled ? "Pause" : "Enable"}</Button><Button size="sm" variant="secondary" disabled={busy} onClick={() => { setComposerOpen(true); setEditingId(automation.id); setForm(parseForm(automation)); setError(""); setMessage(""); }}>Edit</Button><Button size="sm" variant="danger" disabled={busy} onClick={() => void remove(automation)}>Delete</Button></div>} />
      ) : null}

      {composerOpen ? <Dialog open title={editingId ? "Edit automation" : "Add an automation"} description="Choose when it runs and which production line (or objective) it starts." onClose={reset} className="operator-automation-dialog">
        <form className="settings-form"
        onSubmit={(event) => { event.preventDefault(); void save(); }}>
        <div className="section-heading">
          <span className="eyebrow">Trigger and objective</span>
          <Button variant="secondary" type="button" disabled={busy} onClick={reset}>Cancel</Button>
        </div>
        <label className="alert-field" htmlFor="operator-automation-name">
          <span>Name</span>
          <input id="operator-automation-name" name="operator_automation_name" autoComplete="off" value={form.name} required maxLength={120}
            placeholder="e.g. Daily performance summary"
            onChange={(event) => setForm({ ...form, name: event.target.value })} />
        </label>

        <div className="settings-grid">
          <label className="alert-field" htmlFor="operator-automation-trigger">
            <span>Trigger</span>
            <select id="operator-automation-trigger" name="operator_trigger_type" value={form.triggerType}
              onChange={(event) => setForm({ ...form, triggerType: event.target.value as TriggerType })}>
              {TRIGGER_TYPES.map((type) => <option key={type} value={type}>{type}</option>)}
            </select>
          </label>
          {form.triggerType === "schedule" ? (
            <label className="alert-field" htmlFor="operator-schedule-kind">
              <span>Schedule kind</span>
              <select id="operator-schedule-kind" name="operator_schedule_kind" value={form.scheduleKind}
                onChange={(event) => setForm({ ...form, scheduleKind: event.target.value as ScheduleKind })}>
                {SCHEDULE_KINDS.map((kind) => <option key={kind} value={kind}>{kind}</option>)}
              </select>
            </label>
          ) : null}
        </div>

        {form.triggerType === "schedule" && form.scheduleKind !== "interval" ? (
          <>
            <div className="settings-grid">
              <label className="alert-field" htmlFor="operator-schedule-time">
                <span>Time of day</span>
                <input id="operator-schedule-time" name="operator_schedule_time" type="time" value={form.time} required
                  onChange={(event) => setForm({ ...form, time: event.target.value })} />
              </label>
              <label className="alert-field" htmlFor="operator-schedule-tz">
                <span>Timezone</span>
                <input id="operator-schedule-tz" name="operator_schedule_timezone" autoComplete="off" value={form.timezone} required maxLength={64}
                  placeholder="America/New_York" list="operator-schedule-tz-options"
                  onChange={(event) => setForm({ ...form, timezone: event.target.value })} />
                <datalist id="operator-schedule-tz-options">
                  {timezones.map((zone) => <option key={zone} value={zone} />)}
                </datalist>
                <small>IANA name, e.g. America/New_York.</small>
              </label>
            </div>
            {form.scheduleKind === "weekly" ? (
              <fieldset>
                <legend>Days</legend>
                <div className="settings-grid">
                  {DAYS.map((day) => (
                    <label className="checkbox-row" key={day}>
                      <input type="checkbox" name={`operator_schedule_day_${day}`} checked={form.days.includes(day)}
                        onChange={() => setForm((current) => ({
                          ...current,
                          days: current.days.includes(day)
                            ? current.days.filter((item) => item !== day)
                            : [...current.days, day],
                        }))} />
                        {day}
                    </label>
                  ))}
                </div>
              </fieldset>
            ) : null}
          </>
        ) : null}

        {form.triggerType === "schedule" && form.scheduleKind === "interval" ? (
          <label className="alert-field" htmlFor="operator-interval-minutes">
            <span>Every (minutes)</span>
            <input id="operator-interval-minutes" name="operator_interval_minutes" type="number" min={1} max={MAX_INTERVAL_MINUTES} required
              value={form.intervalMinutes}
              onChange={(event) => setForm({ ...form, intervalMinutes: Number(event.target.value) || 1 })} />
            <small>Minimum one minute; the backend never fires faster than it can safely check.</small>
          </label>
        ) : null}

        {form.triggerType === "event" ? (
          <label className="alert-field" htmlFor="operator-event-patterns">
            <span>Event patterns (one per line, max 8)</span>
            <textarea id="operator-event-patterns" name="operator_event_patterns" autoComplete="off" rows={3} value={form.patternsText}
              placeholder={"resource.updated\nproject.*"}
              onChange={(event) => setForm({ ...form, patternsText: event.target.value })} />
            <small>Exact event types, a namespace.* prefix, or * for everything.</small>
          </label>
        ) : null}

        {form.triggerType === "event" ? (
          <>
            <fieldset>
              <legend>Quick setup — when a production line…</legend>
              <div className="settings-grid">
                <label className="alert-field">
                  <span>Line</span>
                  <select name="operator_quick_line" value={quickLine} onChange={(event) => setQuickLine(event.target.value)}>
                    <option value="">Any line</option>
                    {lines.map((line) => <option key={line.id} value={line.id}>{line.name}</option>)}
                  </select>
                </label>
                <label className="alert-field">
                  <span>Moment</span>
                  <select name="operator_quick_event" value={quickEvent} onChange={(event) => setQuickEvent(event.target.value)}>
                    {LINE_EVENTS.map(([type, label]) => <option key={type} value={type}>{label}</option>)}
                  </select>
                </label>
                <div className="ui-field-action">
                  <Button variant="secondary" type="button" onClick={() => setForm((current) => ({
                    ...current,
                    patternsText: quickEvent,
                    whereClauses: quickLine ? [{ path: "payload.line_id", op: "eq", value: quickLine }] : [],
                  }))}>Use this</Button>
                </div>
              </div>
            </fieldset>
            <fieldset>
              <legend>Event filters — every one must match (optional)</legend>
              {form.whereClauses.map((clause, index) => (
                <div className="settings-grid" key={index}>
                  <label className="alert-field">
                    <span>Field</span>
                    <input name={`operator_where_path_${index}`} autoComplete="off" value={clause.path} placeholder="payload.line_id"
                      onChange={(event) => updateWhere(index, { ...clause, path: event.target.value })} />
                  </label>
                  <label className="alert-field">
                    <span>Operator</span>
                    <select name={`operator_where_operator_${index}`} value={clause.op}
                      onChange={(event) => updateWhere(index, { ...clause, op: event.target.value })}>
                      {PLAIN_OPERATORS.map((op) => <option key={op} value={op}>{op}</option>)}
                    </select>
                  </label>
                  <label className="alert-field">
                    <span>Value</span>
                    <input name={`operator_where_value_${index}`} autoComplete="off" value={clause.value}
                      onChange={(event) => updateWhere(index, { ...clause, value: event.target.value })} />
                  </label>
                  <div className="ui-field-action">
                    <Button variant="secondary" type="button" onClick={() => setForm((current) => ({ ...current, whereClauses: current.whereClauses.filter((_, i) => i !== index) }))}>Remove</Button>
                  </div>
                </div>
              ))}
              <Button variant="secondary" type="button" disabled={form.whereClauses.length >= 8} onClick={() => setForm((current) => ({ ...current, whereClauses: [...current.whereClauses, { path: "", op: "eq", value: "" }] }))}>Add filter</Button>
              <p className="muted-text">
                Fields: <code>type</code>, <code>project_id</code> or <code>payload.&lt;name&gt;</code>. Line events carry
                line_id, run_id, status, stage_id and error. With <code>in</code>, separate values with commas.
              </p>
            </fieldset>
            <label className="alert-field" htmlFor="operator-chain-depth">
              <span>Loop protection: longest chain of automation-started runs</span>
              <input id="operator-chain-depth" name="operator_chain_depth" type="number" min={1} max={10} value={form.maxChainDepth}
                onChange={(event) => setForm({ ...form, maxChainDepth: Math.min(10, Math.max(1, Number(event.target.value) || 3)) })} />
              <small>A run started by an automation can start the next one only up to this many links (default 3).</small>
            </label>
          </>
        ) : null}

        {form.triggerType === "condition" ? (
          <fieldset>
            <legend>
              Conditions — fires once each time they become true
            </legend>
            {clauseRows("clauses", CONDITION_OPERATORS, 1)}
            <Button variant="secondary" type="button" disabled={form.clauses.length >= 8} onClick={() => setForm((current) => ({ ...current, clauses: [...current.clauses, emptyClause()] }))}>Add clause</Button>
          </fieldset>
        ) : null}

        <fieldset>
          <legend>
            Only if — checks made at the moment the trigger arrives (optional)
          </legend>
          {clauseRows("guardClauses", PLAIN_OPERATORS, 0)}
          <Button variant="secondary" type="button" disabled={form.guardClauses.length >= 8} onClick={() => setForm((current) => ({ ...current, guardClauses: [...current.guardClauses, emptyClause("all", "eq")] }))}>Add check</Button>
          <p className="muted-text">
            Every "all" check and at least one "any" check must hold, otherwise nothing starts and the firing history says which check stopped it.
          </p>
        </fieldset>
        <datalist id="operator-metric-options">
          {metrics.map((metric) => <option key={metric.metric} value={metric.metric}>{metric.description}</option>)}
        </datalist>

        <label className="checkbox-row" htmlFor="operator-decider-on">
          <input id="operator-decider-on" name="operator_decider_on" type="checkbox" checked={form.deciderOn}
            onChange={(event) => setForm({ ...form, deciderOn: event.target.checked })} />
          Custom logic: run a decider line first and continue only if it says yes
        </label>
        {form.deciderOn ? (
          <>
            <div className="settings-grid">
              <label className="alert-field" htmlFor="operator-decider-line">
                <span>Decider line</span>
                <select id="operator-decider-line" name="operator_decider_line" value={form.deciderLineId} required
                  onChange={(event) => setForm({ ...form, deciderLineId: event.target.value })}>
                  <option value="">Choose a line…</option>
                  {form.deciderLineId && !lines.some((line) => line.id === form.deciderLineId)
                    ? <option value={form.deciderLineId}>{form.deciderLineId}</option> : null}
                  {lines.map((line) => (
                    <option key={line.id} value={line.id} disabled={!line.enabled}>{line.name}{line.enabled ? "" : " (disabled)"}</option>
                  ))}
                </select>
              </label>
              <label className="alert-field" htmlFor="operator-decider-timeout">
                <span>Give up after (minutes)</span>
                <input id="operator-decider-timeout" name="operator_decider_timeout" type="number" min={1} max={1440} value={form.deciderTimeoutMinutes}
                  onChange={(event) => setForm({ ...form, deciderTimeoutMinutes: Number(event.target.value) || 15 })} />
              </label>
            </div>
            <div className="settings-grid">
              <label className="alert-field" htmlFor="operator-decider-path">
                <span>Answer is read from</span>
                <input id="operator-decider-path" name="operator_decider_path" autoComplete="off" value={form.deciderPath} required
                  placeholder="stages.check.output.go"
                  onChange={(event) => setForm({ ...form, deciderPath: event.target.value })} />
              </label>
              <label className="alert-field">
                <span>Operator</span>
                <select name="operator_decider_operator" value={form.deciderOp}
                  onChange={(event) => setForm({ ...form, deciderOp: event.target.value })}>
                  {PLAIN_OPERATORS.map((op) => <option key={op} value={op}>{op}</option>)}
                </select>
              </label>
              <label className="alert-field">
                <span>Means yes when it is</span>
                <input name="operator_decider_value" autoComplete="off" value={form.deciderValue}
                  onChange={(event) => setForm({ ...form, deciderValue: event.target.value })} />
              </label>
            </div>
            <label className="alert-field" htmlFor="operator-decider-payload">
              <span>Decider payload (JSON)</span>
              <textarea id="operator-decider-payload" name="operator_decider_payload" autoComplete="off" rows={3} spellCheck={false}
                value={form.deciderPayloadText} className="ui-mono"
                onChange={(event) => setForm({ ...form, deciderPayloadText: event.target.value })} />
              <small>
                The decider is an ordinary production line, so it can call any installed operation or wait for a review.
                Read its answer from <code>status</code>, <code>vars.&lt;name&gt;</code> or <code>stages.&lt;stage id&gt;.output.&lt;field&gt;</code>.
                A rejected review counts as no.
              </small>
            </label>
          </>
        ) : null}

        <label className="alert-field" htmlFor="operator-action-kind">
          <span>What it runs</span>
          <select id="operator-action-kind" name="operator_action_kind" value={form.actionKind}
            onChange={(event) => setForm({ ...form, actionKind: event.target.value as ActionKind })}>
            <option value="line">A production line</option>
            <option value="objective">An Operator objective</option>
          </select>
        </label>

        {form.actionKind === "line" ? (
          <>
            <label className="alert-field" htmlFor="operator-action-line">
              <span>Production line</span>
              <select id="operator-action-line" name="operator_action_line" value={form.lineId} required
                onChange={(event) => setForm({ ...form, lineId: event.target.value })}>
                <option value="">Choose a line…</option>
                {form.lineId && !lines.some((line) => line.id === form.lineId)
                  ? <option value={form.lineId}>{form.lineId}</option> : null}
                {lines.map((line) => (
                  <option key={line.id} value={line.id} disabled={!line.enabled}>
                    {line.name}{line.enabled ? "" : " (disabled)"}
                  </option>
                ))}
              </select>
            </label>
            <label className="alert-field" htmlFor="operator-action-payload">
              <span>Line payload (JSON)</span>
              <textarea id="operator-action-payload" name="operator_action_payload" autoComplete="off" rows={6} spellCheck={false}
                value={form.payloadText} className="ui-mono"
                onChange={(event) => setForm({ ...form, payloadText: event.target.value })} />
              <small>
                Placeholders filled in at each firing:{" "}
                {LINE_PLACEHOLDERS.map((token) => <span key={token}><code>{token}</code>{" "}</span>)}
                — due_date is the local date in the schedule timezone.
                {form.triggerType === "event" ? <> From the event: <code>{"{{event.payload.run_id}}"}</code>, <code>{"{{event.payload.line_id}}"}</code>, <code>{"{{event.payload.error?}}"}</code>.</> : null}
                {form.deciderOn ? <> From the decider: <code>{"{{decision.value}}"}</code>, <code>{"{{decision.run_id}}"}</code>.</> : null}
              </small>
            </label>
          </>
        ) : null}

        {form.actionKind === "objective" ? <label className="alert-field" htmlFor="operator-objective-template">
          <span>Objective template</span>
          <textarea id="operator-objective-template" name="operator_objective_template" autoComplete="off" rows={4} maxLength={8000} required
            value={form.objectiveTemplate}
            placeholder={"Inspect the previous 24 hours of event and metric activity.\nSummarize important changes and problems."}
            onChange={(event) => setForm({ ...form, objectiveTemplate: event.target.value })} />
          <small>Sent to the Operator each time the trigger fires.</small>
        </label> : null}
        <div className="settings-grid">
          <label className="alert-field" htmlFor="operator-objective-title">
            <span>Objective title (optional)</span>
            <input id="operator-objective-title" name="operator_objective_title" autoComplete="off" value={form.objectiveTitle} maxLength={200}
              placeholder="Daily analysis"
              onChange={(event) => setForm({ ...form, objectiveTitle: event.target.value })} />
          </label>
          <label className="alert-field" htmlFor="operator-cooldown-minutes">
            <span>Cooldown (minutes)</span>
            <input id="operator-cooldown-minutes" name="operator_cooldown_minutes" type="number" min={0} value={form.cooldownMinutes}
              onChange={(event) => setForm({ ...form, cooldownMinutes: Number(event.target.value) || 0 })} />
            <small>Minimum gap between two firings.</small>
          </label>
        </div>
        <div className="settings-grid">
          <label className="checkbox-row" htmlFor="operator-automation-project-limit">
            <input id="operator-automation-project-limit" name="operator_limit_to_project" type="checkbox" checked={form.limitToProject}
              disabled={!projectId}
              onChange={(event) => setForm({ ...form, limitToProject: event.target.checked })} />
            Limit to current project{projectId ? ` (${projectId})` : ""}
          </label>
          <label className="checkbox-row" htmlFor="operator-automation-enabled">
            <input id="operator-automation-enabled" name="operator_automation_enabled" type="checkbox" checked={form.enabled}
              onChange={(event) => setForm({ ...form, enabled: event.target.checked })} />
            Enabled
          </label>
        </div>
        <div className="action-group">
          <Button variant="primary" type="submit" disabled={busy || !form.name.trim()}>
            {busy ? "Saving…" : editingId ? "Save changes" : "Create automation"}
          </Button>
        </div>
        {editingId ? (
          <div>
            <div className="section-heading"><span className="eyebrow">Recent firings</span></div>
            {firings === null ? <p className="muted-text">Loading firings…</p> : null}
            {firings !== null && firings.length === 0 ? <p className="muted-text">It has not fired yet.</p> : null}
            {firings !== null && firings.length > 0 ? (
              <ul aria-label="Recent firings" className="ui-stack" data-gap="snug">
                {firings.map((firing) => (
                  <li key={firing.id}>
                    <Badge tone={FIRING_TONES[firing.status] ?? "neutral"}>{firing.status.replaceAll("_", " ")}</Badge>{" "}
                    {formatWhen(firing.triggered_at)}
                    <small className="muted-text"> · {firing.summary || firing.reason || firing.request_id || ""}</small>
                  </li>
                ))}
              </ul>
            ) : null}
          </div>
        ) : null}
        </form>
      </Dialog> : null}
    </section>
  );

  function updateWhere(index: number, next: WhereDraft) {
    setForm((current) => ({
      ...current,
      whereClauses: current.whereClauses.map((item, i) => (i === index ? next : item)),
    }));
  }

  /** Rows for the condition trigger ("clauses") or the guard ("guardClauses"). */
  function clauseRows(field: "clauses" | "guardClauses", operators: readonly string[], minimum: number) {
    const update = (index: number, next: ClauseDraft) => setForm((current) => ({
      ...current,
      [field]: current[field].map((item, i) => (i === index ? next : item)),
    }));
    return form[field].map((clause, index) => {
      const known = metrics.find((metric) => metric.metric === clause.metric.trim());
      const needsLine = clause.metric.trim().startsWith("line.");
      const otherArgs = (known?.args ?? []).filter((name) => name !== "line_id");
      return (
        <div key={index} className="ui-stack" data-gap="snug">
          <div className="settings-grid">
            <label className="alert-field">
              <span>Must hold</span>
              <select name={`operator_${field}_group_${index}`} value={clause.group}
                onChange={(event) => update(index, { ...clause, group: event.target.value as "all" | "any" })}>
                <option value="all">always (all)</option>
                <option value="any">at least one of (any)</option>
              </select>
            </label>
            <label className="alert-field">
              <span>Metric</span>
              <input name={`operator_${field}_metric_${index}`} autoComplete="off" value={clause.metric}
                placeholder="e.g. line.last_run_status" list="operator-metric-options"
                onChange={(event) => update(index, { ...clause, metric: event.target.value })} />
            </label>
            {needsLine ? (
              <label className="alert-field">
                <span>Line</span>
                <select name={`operator_${field}_line_${index}`} value={clause.lineId}
                  onChange={(event) => update(index, { ...clause, lineId: event.target.value })}>
                  <option value="">Choose a line…</option>
                  {clause.lineId && !lines.some((line) => line.id === clause.lineId)
                    ? <option value={clause.lineId}>{clause.lineId}</option> : null}
                  {lines.map((line) => <option key={line.id} value={line.id}>{line.name}</option>)}
                </select>
              </label>
            ) : null}
            <label className="alert-field">
              <span>Operator</span>
              <select name={`operator_${field}_operator_${index}`} value={clause.op}
                onChange={(event) => update(index, { ...clause, op: event.target.value })}>
                {operators.map((op) => <option key={op} value={op}>{op}</option>)}
              </select>
            </label>
            <label className="alert-field">
              <span>Value</span>
              <input name={`operator_${field}_value_${index}`} autoComplete="off" value={clause.value}
                onChange={(event) => update(index, { ...clause, value: event.target.value })} />
            </label>
            {otherArgs.length || clause.argsText ? (
              <label className="alert-field">
                <span>Options (JSON)</span>
                <input name={`operator_${field}_args_${index}`} autoComplete="off" value={clause.argsText}
                  placeholder={`{"${otherArgs[0] ?? "name"}": …}`}
                  onChange={(event) => update(index, { ...clause, argsText: event.target.value })} />
              </label>
            ) : null}
            <div className="ui-field-action">
              <Button variant="secondary" type="button" disabled={form[field].length <= minimum}
                onClick={() => setForm((current) => ({ ...current, [field]: current[field].filter((_, i) => i !== index) }))}>Remove</Button>
            </div>
          </div>
          {known?.description ? (
            <small className="muted-text">
              {known.description}{otherArgs.length ? ` Options: ${otherArgs.join(", ")}.` : ""}
            </small>
          ) : null}
        </div>
      );
    });
  }
}

function clauseProblem(clauses: ClauseDraft[], label: string): string {
  for (const clause of clauses) {
    if (!clause.metric.trim()) continue;
    if (clause.metric.trim().startsWith("line.") && !clause.lineId) return `Choose the line for the ${label} ${clause.metric.trim()}.`;
    if (parseArgs(clause.argsText) === null) return `The options of the ${label} ${clause.metric.trim()} must be a JSON object.`;
  }
  return "";
}

function validate(form: AutomationForm): string {
  if (!form.name.trim()) return "Give the automation a name.";
  if (form.actionKind === "objective" && !form.objectiveTemplate.trim()) return "Write the objective the Operator should run.";
  if (form.actionKind === "line") {
    if (!form.lineId) return "Choose the production line to run.";
    let parsed: unknown;
    try { parsed = JSON.parse(form.payloadText || "{}"); }
    catch { return "The line payload must be valid JSON."; }
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return "The line payload must be a JSON object.";
    const tokens = (form.payloadText.match(/\{\{[^}]*\}\}/g) ?? []).map((token) => `{{${token.slice(2, -2).trim()}}}`);
    const unknown = tokens.filter((token) => !(LINE_PLACEHOLDERS as readonly string[]).includes(token)
      && !/^\{\{(event|automation|decision)\.[A-Za-z0-9_.-]+\??\}\}$/.test(token));
    if (unknown.length) return `Unknown placeholder ${unknown[0]}. Use ${LINE_PLACEHOLDERS.join(", ")}.`;
    if (form.triggerType !== "event" && tokens.some((token) => token.startsWith("{{event."))) {
      return "{{event…}} values exist only for an event trigger.";
    }
    if (!form.deciderOn && tokens.some((token) => token.startsWith("{{decision."))) {
      return "{{decision…}} values exist only with a decider line.";
    }
  }
  if (form.triggerType === "event") {
    const bad = form.whereClauses.find((clause) => clause.path.trim() && !WHERE_PATH.test(clause.path.trim()));
    if (bad) return `"${bad.path}" is not a filter field. Use type, project_id or payload.<name>.`;
  }
  const guardProblem = clauseProblem(form.guardClauses, "check");
  if (guardProblem) return guardProblem;
  if (form.guardClauses.some((clause) => clause.metric.trim() && !clause.value.trim())) return "Give every check a value.";
  if (form.deciderOn) {
    if (!form.deciderLineId) return "Choose the decider line.";
    if (!DECIDE_PATH.test(form.deciderPath.trim())) {
      return "Say where the decider's answer is: status, vars.<name> or stages.<stage id>.output.<field>.";
    }
    try {
      const parsed: unknown = JSON.parse(form.deciderPayloadText || "{}");
      if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return "The decider payload must be a JSON object.";
    } catch { return "The decider payload must be valid JSON."; }
  }
  if (form.triggerType === "schedule") {
    if (form.scheduleKind !== "interval") {
      if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(form.time)) return "Use a valid HH:MM time.";
      if (!form.timezone.trim()) return "Name a timezone so the schedule fires at your local time.";
    }
    if (form.scheduleKind === "weekly" && form.days.length === 0) {
      return "Pick at least one day for a weekly schedule.";
    }
  }
  if (form.triggerType === "event" && form.patternsText.split("\n").filter((line) => line.trim()).length === 0) {
    return "Add at least one event pattern.";
  }
  if (form.triggerType === "condition") {
    if (!form.clauses.some((clause) => clause.metric.trim())) return "Add at least one condition metric.";
    const problem = clauseProblem(form.clauses, "condition");
    if (problem) return problem;
  }
  return "";
}
