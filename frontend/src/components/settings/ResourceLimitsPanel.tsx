import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, describeApiError, type ResourceLimitField, type ResourceLimitValue, type ResourceLimitWorker } from "../../api/client";
import { Badge, Button, FormField, Input, useToast } from "../ui";
import { SettingsSection as Section } from "./SettingsSection";
import styles from "./Settings.module.css";

const GIB = 1_073_741_824;

/** Values are edited in friendly units: GiB, GB, cores, minutes or a count. */
function displayUnit(field: ResourceLimitField): { label: string; factor: number } {
  if (field.unit === "bytes") return field.key === "build_disk_bytes" ? { label: "GB", factor: 1_000_000_000 } : { label: "GiB", factor: GIB };
  if (field.unit === "millicpu") return { label: "cores", factor: 1000 };
  if (field.unit === "seconds") return { label: "minutes", factor: 60 };
  return { label: "", factor: 1 };
}

function show(value: number | null | undefined, field: ResourceLimitField): string {
  if (value === null || value === undefined) return "—";
  const unit = displayUnit(field);
  const amount = value / unit.factor;
  const text = Number.isInteger(amount) ? String(amount) : amount.toFixed(2).replace(/0+$/, "").replace(/\.$/, "");
  return unit.label ? `${text} ${unit.label}` : text;
}

function gib(bytes: number): string { return `${(bytes / GIB).toFixed(1).replace(/\.0$/, "")} GiB`; }
function cores(millis: number): string { return `${(millis / 1000).toFixed(2).replace(/0+$/, "").replace(/\.$/, "")} cores`; }

function toRaw(text: string, field: ResourceLimitField): number | null {
  if (!text.trim()) return null;
  const amount = Number(text);
  if (!Number.isFinite(amount)) return Number.NaN;
  return Math.round(amount * displayUnit(field).factor);
}

function WorkerLimits({ worker, fields, onSaved }: { worker: ResourceLimitWorker; fields: ResourceLimitField[]; onSaved: (worker: ResourceLimitWorker) => void }) {
  const { addToast } = useToast();
  const values = Object.fromEntries(worker.limits.map((item) => [item.key, item])) as Record<string, ResourceLimitValue>;
  const initial = () => Object.fromEntries(fields.map((field) => {
    const configured = values[field.key]?.configured;
    return [field.key, configured === null || configured === undefined ? "" : String(configured / displayUnit(field).factor)];
  }));
  const [draft, setDraft] = useState<Record<string, string>>(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);

  async function save(event: FormEvent) {
    event.preventDefault(); setError(""); setWarnings([]);
    const changes: Record<string, number | null> = {};
    for (const field of fields) {
      const item = values[field.key];
      if (!item?.available) continue;
      const raw = toRaw(draft[field.key] ?? "", field);
      if (Number.isNaN(raw)) { setError(`${field.label} must be a number.`); return; }
      if (raw !== (item.configured ?? null)) changes[field.key] = raw;
    }
    if (!Object.keys(changes).length) { setError("Nothing changed."); return; }
    setBusy(true);
    try {
      const saved = await api.saveResourceLimits(worker.worker_id, changes);
      setWarnings(saved.warnings || []);
      onSaved(saved);
      addToast({ tone: "success", message: "Resource limits saved. New builds and runtimes use them immediately." });
    } catch (caught) { setError(describeApiError(caught, "Resource limits could not be saved.")); }
    finally { setBusy(false); }
  }

  const lanes: Array<{ lane: "runtime" | "build"; title: string }> = [{ lane: "runtime", title: "Private runtimes" }, { lane: "build", title: "Source builds" }];
  return <form onSubmit={(event) => void save(event)} className="page-stack">
    {worker.host ? <p className={styles.note}>
      Server: {gib(worker.host.memory_bytes)} memory, {cores(worker.host.cpu_millis)}. {gib(worker.host.reserved_memory_bytes)} is kept back for Lynewright and the system, so ceilings stop there.
    </p> : <p className={styles.note}>This worker has not reported its server size yet. Until it is updated, its current limits are also its ceilings.</p>}
    {worker.runtime_usage ? <p className={styles.note}>In use now: {worker.runtime_usage.runtimes ?? 0} runtimes reserving {gib(worker.runtime_usage.reserved_memory_bytes ?? 0)}.</p> : null}
    {lanes.map(({ lane, title }) => <fieldset key={lane} className="page-stack">
      <legend><strong>{title}</strong></legend>
      {fields.filter((field) => field.lane === lane).map((field) => {
        const item = values[field.key];
        const unit = displayUnit(field);
        const id = `${worker.worker_id}-${field.key}`;
        if (!item?.available) return <p key={field.key} className={styles.note}>{field.label}: waiting for the worker to report.</p>;
        return <FormField key={field.key} label={field.label} htmlFor={id}
          helpText={<>{field.description} Default {show(item.default, field)} · ceiling {show(item.ceiling, field)} · now {show(item.effective, field)}{item.configured === null ? " (default)" : ""}. Leave empty to use the default.</>}>
          <Input id={id} type="number" inputMode="decimal" min={field.minimum / unit.factor} max={(item.ceiling ?? 0) / unit.factor} step="any"
            placeholder={show(item.default, field)} value={draft[field.key] ?? ""}
            onChange={(event) => setDraft((current) => ({ ...current, [field.key]: event.target.value }))} />
        </FormField>;
      })}
    </fieldset>)}
    {error ? <p role="alert" className="form-error">{error}</p> : null}
    {warnings.map((warning) => <p key={warning} role="status" className={styles.note}>{warning}</p>)}
    <footer className="dialog-actions">
      <Button type="submit" busy={busy}>Save limits</Button>
      <Button type="button" variant="secondary" onClick={() => { setDraft(initial()); setError(""); }}>Reset form</Button>
    </footer>
    {worker.updated_at ? <p className={styles.note}>Last changed by {worker.updated_by} on {new Date(worker.updated_at * 1000).toLocaleString()}.</p> : null}
  </form>;
}

export function ResourceLimitsPanel() {
  const [workers, setWorkers] = useState<ResourceLimitWorker[]>([]);
  const [fields, setFields] = useState<ResourceLimitField[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const reload = useCallback(async () => {
    setLoading(true); setError("");
    try { const overview = await api.getResourceLimits(); setWorkers(overview.workers); setFields(overview.fields); }
    catch (caught) { setError(describeApiError(caught, "Resource limits could not be loaded.")); }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { void reload(); }, [reload]);
  return <div className="page-stack">
    <Section title="Resource limits" description="Raise or lower memory, CPU, disk and time for source builds and private runtimes. Changes apply to new builds and runtimes at once; nothing already running is stopped. Each worker refuses anything above its server's ceiling.">
      {loading ? <p role="status" className={styles.note}>Loading resource limits…</p> : null}
      {error ? <div><p role="alert" className="form-error">{error}</p><Button variant="secondary" onClick={() => void reload()}>Try again</Button></div> : null}
      {!loading && !error && !workers.length ? <p className={styles.note}>No enrolled workers yet.</p> : null}
    </Section>
    {workers.map((worker) => <Section key={worker.worker_id} title={<>{worker.name} {worker.enabled ? null : <Badge tone="warning">Revoked</Badge>}</>} description={worker.worker_id}>
      <WorkerLimits worker={worker} fields={fields} onSaved={(saved) => setWorkers((current) => current.map((item) => item.worker_id === saved.worker_id ? saved : item))} />
    </Section>)}
  </div>;
}
