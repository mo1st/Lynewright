import { useCallback, useEffect, useState, type FormEvent } from "react";
import { api, apiRequest, describeApiError, getActiveTenantId, type CurrentUserTenant } from "../../api/client";
import { useProject } from "../../context/ProjectContext";
import { Banner, Button, FormField, Select, useToast } from "../ui";
import { SettingsSection as Section } from "./SettingsSection";
import styles from "./Settings.module.css";

export function ProjectsPanel() {
  const { projects } = useProject();
  const { addToast } = useToast();
  const [tenant, setTenant] = useState<CurrentUserTenant | null>(null);
  const [chosen, setChosen] = useState("");
  const [loadError, setLoadError] = useState("");
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);

  const load = useCallback(async () => {
    setLoadError("");
    try {
      const all = await api.tenants();
      const current = all.find((item) => item.id === getActiveTenantId()) ?? all[0];
      if (!current) throw new Error("No workspace was found.");
      setTenant(current); setChosen(current.preferred_project_id ?? "");
    } catch (caught) { setLoadError(describeApiError(caught, "The default project could not be loaded.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const name = (id: string | null | undefined) => projects.find((item) => item.project_id === id)?.name || id || "none";

  async function save(event: FormEvent) {
    event.preventDefault(); setError("");
    if (!tenant) return;
    setSaving(true);
    try {
      const result = await apiRequest<{ default_project_id: string; preferred_project_id: string | null }>(`/api/tenants/${encodeURIComponent(tenant.id)}/default-project`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ project_id: chosen || null }),
      });
      setTenant({ ...tenant, ...result });
      addToast({ tone: "success", message: `Assistants now use ${name(result.default_project_id)} when they name no project.` });
    } catch (caught) { setError(describeApiError(caught, "The default project could not be saved.")); }
    finally { setSaving(false); }
  }

  return <Section title="Default project" description="Used when an assistant does not say which project it means. A connection limited to certain projects stays inside them.">
    {loadError ? <><Banner tone="danger">{loadError}</Banner><div><Button variant="secondary" onClick={() => void load()}>Try again</Button></div></>
      : !tenant ? <p role="status" className={styles.note}>Loading projects…</p>
        : <form className="page-stack" onSubmit={(event) => void save(event)}>
          <p className={styles.note}>In use now: <strong>{name(tenant.default_project_id)}</strong>{tenant.preferred_project_id ? "" : " (the oldest project)"}</p>
          <FormField label="Default project" htmlFor="default-project">
            <Select id="default-project" value={chosen} onChange={(event) => { setChosen(event.target.value); setError(""); }}>
              <option value="">Automatic (the oldest project)</option>
              {projects.map((project) => <option key={project.project_id} value={project.project_id}>{project.name || project.project_id}</option>)}
            </Select>
          </FormField>
          {error ? <p role="alert" className="form-error">{error}</p> : null}
          <footer className="dialog-actions"><Button type="submit" busy={saving} disabled={chosen === (tenant.preferred_project_id ?? "")}>Save</Button></footer>
        </form>}
  </Section>;
}
