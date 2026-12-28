import { useCallback, useEffect, useState, type FormEvent } from "react";
import { describeApiError } from "../../api/client";
import { healthApi, type HealthItem, type HealthNumber, type HealthSettings, type HealthState, type HealthStatus } from "../../api/healthClient";
import { useProject } from "../../context/ProjectContext";
import { absoluteTime } from "../../lib/time";
import { Badge, Banner, Button, FormField, Input, Select, Switch, useToast, type BadgeTone } from "../ui";
import { notWatching, Problem } from "../health/HealthCard";
import { MuteControl } from "../health/MuteControl";
import { useMuting } from "../health/useMuting";
import { SettingsSection as Section } from "./SettingsSection";
import styles from "./Settings.module.css";
import health from "../health/Health.module.css";

const STATE: Record<HealthStatus, { label: string; tone: BadgeTone }> = {
  ok: { label: "Fine", tone: "success" }, warning: { label: "Warning", tone: "warning" }, bad: { label: "Not working", tone: "danger" },
  unknown: { label: "Not checked", tone: "neutral" }, info: { label: "Note", tone: "neutral" },
};

type Draft = { enabled: boolean; project_id: string; quiet_from: string; quiet_to: string; timezone: string; numbers: Record<string, string>; thresholds: Record<string, string> };

const draftOf = (value: HealthSettings): Draft => ({
  enabled: value.enabled, project_id: value.project_id, quiet_from: value.quiet_from, quiet_to: value.quiet_to, timezone: value.timezone,
  numbers: Object.fromEntries(value.numbers.map((item) => [item.key, String(item.value)])),
  thresholds: Object.fromEntries(value.checks.flatMap((check) => check.thresholds).map((item) => [item.key, String(item.value)])),
});

/** Only what differs from the stored settings; an emptied number goes back to its default. */
export function healthChanges(stored: HealthSettings, draft: Draft): Record<string, unknown> {
  const changes: Record<string, unknown> = {};
  for (const key of ["enabled", "project_id", "quiet_from", "quiet_to", "timezone"] as const) if (draft[key] !== stored[key]) changes[key] = draft[key];
  const changed = (items: HealthNumber[], texts: Record<string, string>) => {
    const out: Record<string, number | null> = {};
    for (const item of items) {
      const text = (texts[item.key] ?? "").trim();
      if (text === String(item.value) || (!text && item.value === item.default)) continue;
      out[item.key] = text ? Number(text) : null;
    }
    return out;
  };
  Object.assign(changes, changed(stored.numbers, draft.numbers));
  const thresholds = changed(stored.checks.flatMap((check) => check.thresholds), draft.thresholds);
  if (Object.keys(thresholds).length) changes.thresholds = thresholds;
  return changes;
}

function NumberField({ item, value, onChange }: { item: HealthNumber; value: string; onChange: (next: string) => void }) {
  return <FormField label={`${item.label} (${item.unit})`} htmlFor={`health-${item.key}`}
    helpText={`${item.description ? `${item.description} ` : ""}From ${item.minimum} to ${item.maximum}. Default ${item.default}.`}>
    <Input id={`health-${item.key}`} type="number" inputMode="numeric" min={item.minimum} max={item.maximum} step={1} placeholder={String(item.default)} value={value} onChange={(event) => onChange(event.target.value)} />
  </FormField>;
}

export function HealthPanel() {
  const { projects } = useProject();
  const { addToast } = useToast();
  const [state, setState] = useState<HealthState | null>(null);
  const [stored, setStored] = useState<HealthSettings | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const apply = (value: HealthSettings) => { setStored(value); setDraft(draftOf(value)); };
  const load = useCallback(async () => {
    setLoadError("");
    try { const [status, settings] = await Promise.all([healthApi.status(), healthApi.settings()]); setState(status); apply(settings); }
    catch (caught) { setLoadError(describeApiError(caught, "The health settings could not be loaded.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  // Muting reloads the checks and the muted list, but keeps what is being typed.
  const reread = useCallback(async () => {
    const [status, settings] = await Promise.all([healthApi.status(), healthApi.settings()]);
    setState(status); setStored((old) => old ? { ...old, muted: settings.muted } : settings);
  }, []);
  const { busy, mute, unmute } = useMuting(reread);

  if (loadError) return <Section title="Health"><Banner tone="danger">{loadError}</Banner><div><Button variant="secondary" onClick={() => void load()}>Try again</Button></div></Section>;
  if (!state || !stored || !draft) return <Section title="Health"><p role="status" className={styles.note}>Loading health…</p></Section>;

  const changes = healthChanges(stored, draft);
  const set = (next: Partial<Draft>) => { setDraft({ ...draft, ...next }); setError(""); };

  async function save(event: FormEvent) {
    event.preventDefault(); setError("");
    if (!Object.keys(changes).length) { setError("Nothing changed."); return; }
    setSaving(true);
    try {
      apply(await healthApi.saveSettings(changes));
      addToast({ tone: "success", message: "Saved. It applies from the next look." });
      setState(await healthApi.status().catch(() => state!));
    } catch (caught) { setError(describeApiError(caught, "The settings could not be saved.")); }
    finally { setSaving(false); }
  }

  const nameOf = (checkId: string, target: string) => {
    const check = state.checks.find((item) => item.check_id === checkId);
    const item = check?.items?.find((one) => one.target === target);
    const title = check?.title ?? "A check that no longer exists";
    return target && item ? `${title}: ${item.name}` : title;
  };
  const isMuted = (checkId: string, target: string) => stored.muted.some((item) => item.check_id === checkId && (item.target === "" || item.target === target));
  const wrong = (item: HealthItem) => item.status === "bad" || item.status === "warning";

  return <div className="page-stack">
    <Section title="Health" description="Lynewright checks itself and writes to you in Telegram when something stops working.">
      {!state.watching ? <Banner tone="warning" title="Nothing is being watched">{notWatching(state)}</Banner> : null}
      <ul className={health.list} aria-label="Health checks">{state.checks.map((check) => <li key={check.check_id} className={health.item}>
        <div className={health.heading}><strong>{check.title}</strong><Badge tone={STATE[check.status].tone}>{STATE[check.status].label}</Badge></div>
        <p className={health.text}>{check.summary}</p>
        {(check.items ?? []).filter(wrong).map((item) => <div key={item.target} className={health.item}>
          <Problem item={item} />
          {!isMuted(check.check_id, item.target) ? <MuteControl name={item.name} busy={busy === `${check.check_id}:${item.target}`} onMute={(hours) => void mute(check.check_id, item.target, hours)} /> : <p className={health.facts}>Muted</p>}
        </div>)}
      </li>)}</ul>
    </Section>
    <Section title="Muted" description="No messages are sent about these.">
      {stored.muted.length ? <ul className={health.list} aria-label="Muted">{stored.muted.map((item) => <li key={`${item.check_id}:${item.target}`} className={health.mutedRow}>
        <span className={health.text}><strong>{nameOf(item.check_id, item.target)}</strong> {item.until === null ? "until turned on again" : `until ${absoluteTime(item.until)}`}</span>
        <Button variant="secondary" size="sm" aria-label={`Unmute ${nameOf(item.check_id, item.target)}`} disabled={busy === `${item.check_id}:${item.target}`} onClick={() => void unmute(item.check_id, item.target)}>Unmute</Button>
      </li>)}</ul> : <p className={health.text}>Nothing is muted.</p>}
    </Section>
    <Section title="Health settings">
      <form noValidate className="page-stack" onSubmit={(event) => void save(event)}>
        <Switch name="health-enabled" label="Check and tell me" checked={draft.enabled} onChange={(enabled) => set({ enabled })} />
        <FormField label="Send health messages to" htmlFor="health-project" helpText="The Telegram chat of this project. Its notification switch for Lynewright health must be on.">
          <Select id="health-project" value={draft.project_id} onChange={(event) => set({ project_id: event.target.value })}>
            <option value="">Automatic (the chat used last)</option>
            {projects.map((project) => <option key={project.project_id} value={project.project_id}>{project.name || project.project_id}</option>)}
            {draft.project_id && !projects.some((project) => project.project_id === draft.project_id) ? <option value={draft.project_id}>A project that is not listed</option> : null}
          </Select>
        </FormField>
        <div className={health.times}>
          <FormField label="Quiet from" htmlFor="health-quiet-from"><Input id="health-quiet-from" type="time" value={draft.quiet_from} onChange={(event) => set({ quiet_from: event.target.value })} /></FormField>
          <FormField label="Quiet until" htmlFor="health-quiet-to"><Input id="health-quiet-to" type="time" value={draft.quiet_to} onChange={(event) => set({ quiet_to: event.target.value })} /></FormField>
          <FormField label="Time zone" htmlFor="health-timezone"><Input id="health-timezone" value={draft.timezone} placeholder="UTC" onChange={(event) => set({ timezone: event.target.value })} /></FormField>
        </div>
        <p className={health.facts}>In quiet hours only urgent problems are sent. Leave both times empty to turn quiet hours off.</p>
        <details className={styles.advanced}>
          <summary>How often it looks</summary>
          <div className={styles.advancedBody}>{stored.numbers.map((item) => <NumberField key={item.key} item={item} value={draft.numbers[item.key] ?? ""} onChange={(next) => set({ numbers: { ...draft.numbers, [item.key]: next } })} />)}</div>
        </details>
        <details className={styles.advanced}>
          <summary>Limits of each check</summary>
          <div className={styles.advancedBody}>{stored.checks.filter((check) => check.thresholds.length).map((check) => <fieldset key={check.check_id} className={styles.stack}>
            <legend>{check.title}</legend>
            {check.thresholds.map((item) => <NumberField key={item.key} item={item} value={draft.thresholds[item.key] ?? ""} onChange={(next) => set({ thresholds: { ...draft.thresholds, [item.key]: next } })} />)}
          </fieldset>)}</div>
        </details>
        {error ? <p role="alert" className="form-error">{error}</p> : null}
        <footer className="dialog-actions">
          <Button type="submit" busy={saving}>Save</Button>
          <Button type="button" variant="secondary" onClick={() => { apply(stored); setError(""); }}>Reset form</Button>
        </footer>
      </form>
    </Section>
  </div>;
}
