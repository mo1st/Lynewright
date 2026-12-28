import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, describeApiError, type RuntimeLimitsOverview } from "../../api/client";
import { Button, FormField, Input, useToast } from "../ui";
import { SettingsSection as Section } from "./SettingsSection";
import styles from "./Settings.module.css";

function seconds(value: number, unit = "seconds"): string {
  if (unit === "runs" && value === 0) return "off";
  if (unit === "minutes") return `${value} min`;
  if (unit === "bytes") return `${Math.round(value / 1024)} KiB`;
  if (unit !== "seconds") return `${value} ${unit}`;
  return value >= 120 && value % 60 === 0 ? `${value} s (${value / 60} min)` : `${value} s`;
}

export function RuntimeLimitsPanel() {
  const { addToast } = useToast();
  const [overview, setOverview] = useState<RuntimeLimitsOverview | null>(null);
  const [draft, setDraft] = useState<Record<string, string>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const apply = (view: RuntimeLimitsOverview) => {
    setOverview(view);
    setDraft(Object.fromEntries(view.limits.map((item) => [item.key, item.configured === null ? "" : String(item.configured)])));
  };
  const reload = useCallback(async () => {
    setLoading(true); setError("");
    try { apply(await api.getRuntimeLimits()); }
    catch (caught) { setError(describeApiError(caught, "Limits could not be loaded.")); }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { void reload(); }, [reload]);

  async function save(event: FormEvent) {
    event.preventDefault(); setError("");
    if (!overview) return;
    const changes: Record<string, number | null> = {};
    for (const item of overview.limits) {
      const text = (draft[item.key] ?? "").trim();
      const value = text ? Number(text) : null;
      if (value !== null && (!Number.isInteger(value) || value < item.minimum || value > item.maximum)) {
        setError(`${item.label} must be a whole number between ${item.minimum} and ${item.maximum} ${item.unit}.`); return;
      }
      if (value !== item.configured) changes[item.key] = value;
    }
    if (!Object.keys(changes).length) { setError("Nothing changed."); return; }
    setBusy(true);
    try {
      apply(await api.saveRuntimeLimits(changes));
      addToast({ tone: "success", message: "Limits saved. The next step uses them; no restart needed." });
    } catch (caught) { setError(describeApiError(caught, "Limits could not be saved.")); }
    finally { setBusy(false); }
  }

  return <div className="page-stack">
    <Section title="Limits" description="How long AI and search steps may run. Raise them for slow models or long scripts. Changes apply to the next step without a restart.">
      {loading ? <p role="status" className={styles.note}>Loading limits…</p> : null}
      {overview ? <form noValidate onSubmit={(event) => void save(event)} className="page-stack">
        {overview.limits.map((item) => <FormField key={item.key} label={item.label} htmlFor={`limit-${item.key}`}
          helpText={<>{item.description} Default {seconds(item.default, item.unit)} · maximum {seconds(item.maximum, item.unit)} · now {seconds(item.effective, item.unit)}{item.configured === null ? " (default)" : ""}. Leave empty to use the default.</>}>
          <Input id={`limit-${item.key}`} type="number" inputMode="numeric" min={item.minimum} max={item.maximum} step={1}
            placeholder={String(item.default)} value={draft[item.key] ?? ""}
            onChange={(event) => setDraft((current) => ({ ...current, [item.key]: event.target.value }))} />
        </FormField>)}
        {error ? <p role="alert" className="form-error">{error}</p> : null}
        <footer className="dialog-actions">
          <Button type="submit" busy={busy}>Save limits</Button>
          <Button type="button" variant="secondary" onClick={() => { apply(overview); setError(""); }}>Reset form</Button>
        </footer>
        {overview.updated_at ? <p className={styles.note}>Last changed by {overview.updated_by} on {new Date(overview.updated_at * 1000).toLocaleString()}.</p> : null}
      </form> : error ? <div><p role="alert" className="form-error">{error}</p><Button variant="secondary" onClick={() => void reload()}>Try again</Button></div> : null}
    </Section>
    {overview?.read_only.length ? <Section title="Fixed limits" description="These cannot be changed here.">
      {overview.read_only.map((item) => <p key={item.key} className={styles.note}><strong>{item.label}: {item.value} {item.unit}.</strong> {item.reason}</p>)}
    </Section> : null}
  </div>;
}
