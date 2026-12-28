import { createContext, type ReactNode, useCallback, useContext, useEffect, useMemo, useState } from "react";
import { attentionApi } from "../api/attentionClient";
import { api, getActiveTenantId, setActiveProjectId } from "../api/client";
import { requestNavigation } from "../router";

export type TenantProject = { project_id: string; tenant_id: string; name?: string };
type ProjectContextValue = { projectId: string; projects: TenantProject[]; loading: boolean; error: string; selectProject(projectId: string): void; refreshProjects(): Promise<void> };
const EMPTY: ProjectContextValue = { projectId: "", projects: [], loading: false, error: "", selectProject: () => undefined, refreshProjects: async () => undefined };
const ProjectContext = createContext(EMPTY);
/** Holds only what the person chose. The key before this one also held automatic picks, so it says nothing about their choice. */
const storageKey = (tenantId: string) => `lynewright.chosen-project:${tenantId || "default"}`;
const OVERVIEW_KEEP_MS = 10_000;

const linkedProject = () => new URLSearchParams(window.location.search).get("project") ?? "";

/** Without a choice, the project where something happened last is the one a person most likely wants to see. */
async function busiestProject(available: TenantProject[]): Promise<string> {
  if (available.length < 2) return "";
  try {
    const { projects } = await attentionApi.overview(OVERVIEW_KEEP_MS);
    const active = projects.filter((item) => item.last_activity_at !== null && available.some((project) => project.project_id === item.project_id));
    return active.sort((a, b) => (b.last_activity_at ?? 0) - (a.last_activity_at ?? 0))[0]?.project_id ?? "";
  } catch { return ""; }
}

export function ProjectProvider({ children }: { children: ReactNode }) {
  const [projectId, setProjectId] = useState("");
  const [projects, setProjects] = useState<TenantProject[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const open = useCallback((next: string) => { setProjectId(next); setActiveProjectId(next); }, []);
  const refreshProjects = useCallback(async () => {
    setLoading(true); setError(""); open("");
    try {
      const user = await api.me();
      const tenantId = getActiveTenantId() || user.active_tenant_id || user.tenants[0]?.id || "";
      const available = tenantId ? await api.listTenantProjects(tenantId) : [];
      const known = (id: string | null | undefined) => available.find((item) => item.project_id === id)?.project_id;
      const next = known(linkedProject()) ?? known(window.localStorage.getItem(storageKey(tenantId)))
        ?? known(await busiestProject(available)) ?? user.tenants.find((item) => item.id === tenantId)?.default_project_id ?? available[0]?.project_id ?? "";
      setProjects(available); open(next);
    } catch (caught) { setError(caught instanceof Error ? caught.message : "Project context could not load."); }
    finally { setLoading(false); }
  }, [open]);
  useEffect(() => { void refreshProjects(); window.addEventListener("lynewright:tenant-change", refreshProjects); return () => window.removeEventListener("lynewright:tenant-change", refreshProjects); }, [refreshProjects]);
  // A link to something in another project opens that project, without changing which one the person chose.
  useEffect(() => {
    const follow = () => { const next = linkedProject(); if (next && next !== projectId && projects.some((item) => item.project_id === next)) open(next); };
    window.addEventListener("popstate", follow); window.addEventListener("lynewright:navigate", follow);
    return () => { window.removeEventListener("popstate", follow); window.removeEventListener("lynewright:navigate", follow); };
  }, [open, projectId, projects]);
  const selectProject = useCallback((next: string) => {
    if (!projects.some((item) => item.project_id === next) || next === projectId) return;
    const commit = () => {
      open(next); window.localStorage.setItem(storageKey(getActiveTenantId()), next);
      if (!linkedProject()) return;
      const url = new URL(window.location.href); url.searchParams.set("project", next);
      window.history.replaceState(window.history.state, "", `${url.pathname}${url.search}${url.hash}`);
    };
    if (requestNavigation({ kind: "project", target: next, commit })) commit();
  }, [open, projectId, projects]);
  const value = useMemo(() => ({ projectId, projects, loading, error, selectProject, refreshProjects }), [projectId, projects, loading, error, selectProject, refreshProjects]);
  return <ProjectContext.Provider value={value}>{children}</ProjectContext.Provider>;
}
export function useProject(): ProjectContextValue { return useContext(ProjectContext); }
