import { useEffect, useState, type ReactNode } from "react";
import { Activity, Bot, ChevronRight, Cpu, Database, FolderKanban, HeartPulse, KeyRound, MessageCircle, Settings2, Share2, ShieldCheck, Sparkles, Timer, Users, type LucideIcon } from "lucide-react";
import { api } from "../../api/client";
import { navigate } from "../../router";
import { useProject } from "../../context/ProjectContext";
import { FormField, PageHeader, Select } from "../ui";
import styles from "./Settings.module.css";

type Destination = { path: string; label: string; description: string; icon: LucideIcon; admin?: boolean };
const groups: Array<{ label: string; items: Destination[] }> = [
  { label: "Intelligence", items: [
    { path: "/settings", label: "AI providers", description: "Models, connections & fallback order", icon: Sparkles },
    { path: "/settings/assistants", label: "External assistants", description: "MCP, API access & plan approvals", icon: Bot, admin: true },
    { path: "/settings/operator", label: "Internal operator", description: "Roles, permissions & automation", icon: Settings2 },
  ] },
  { label: "Connections", items: [
    { path: "/settings/telegram", label: "Telegram", description: "Bot connection & notifications", icon: MessageCircle },
    { path: "/settings/credentials", label: "Credentials", description: "Stored secrets & their references", icon: KeyRound, admin: true },
  ] },
  { label: "Administration", items: [
    { path: "/settings/users", label: "Users & access", description: "Accounts, roles & sign-in", icon: Users, admin: true },
    { path: "/settings/projects", label: "Projects", description: "Default project for assistants", icon: FolderKanban, admin: true },
    { path: "/settings/health", label: "Health", description: "Self-checks, quiet hours & muting", icon: HeartPulse, admin: true },
    { path: "/settings/media", label: "Stored files", description: "Generated media & storage", icon: Database, admin: true },
    { path: "/settings/limits", label: "Limits", description: "Time limits for AI writer, CLI runner and asset search", icon: Timer, admin: true },
    { path: "/settings/resources", label: "Resource limits", description: "Memory, CPU & disk for builds and runtimes", icon: Cpu, admin: true },
    { path: "/settings/logs", label: "Application logs", description: "Events, errors & diagnostics", icon: Activity },
  ] },
];

export function SettingsWorkspace({ routePath, isAdmin, children }: { routePath: string; isAdmin: boolean; children: ReactNode }) {
  const { projectId, projects } = useProject();
  const [socialEnabled, setSocialEnabled] = useState(false);
  useEffect(() => {
    if (!isAdmin) { setSocialEnabled(false); return; }
    let active = true;
    api.getSocialOAuthStatus().then((value) => { if (active) setSocialEnabled(value.enabled); }).catch(() => { if (active) setSocialEnabled(false); });
    return () => { active = false; };
  }, [isAdmin]);
  const projectName = projects.find((project) => project.project_id === projectId)?.name || "No project selected";
  const socialItem: Destination = { path: "/settings/social", label: "Social accounts", description: "Connect Facebook, Instagram, and YouTube", icon: Share2, admin: true };
  const visibleGroups = groups.map((group) => ({
    ...group,
    items: [...group.items, ...(group.label === "Connections" && socialEnabled ? [socialItem] : [])].filter((item) => !item.admin || isAdmin),
  }));
  const selected = visibleGroups.flatMap((group) => group.items).find((item) => item.path === routePath);
  return <div className={styles.workspace}>
    <PageHeader title="Settings" description="Configure your workspace, connections, and access." />
    <div className={styles.layout}>
      <aside className={styles.sidebar}>
        <div className={styles.mobileNavigation}>
          <FormField label="Settings section" htmlFor="settings-section">
            <Select id="settings-section" value={selected?.path || "/settings"} onChange={(event) => navigate(event.target.value)}>
              {visibleGroups.filter((group) => group.items.length).map((group) => <optgroup label={group.label} key={group.label}>
                {group.items.map((item) => <option value={item.path} key={item.path}>{item.label}</option>)}
              </optgroup>)}
            </Select>
          </FormField>
        </div>
        <nav aria-label="Settings sections" className={styles.navigation}>
          {visibleGroups.filter((group) => group.items.length).map((group) => <div key={group.label} className={styles.navGroup}>
            <p className={styles.groupLabel}>{group.label}</p>
            {group.items.map(({ path, label, description, icon: Icon }) => <a key={path} href={path}
              aria-current={path === routePath ? "page" : undefined}
              className={`${styles.navLink} ${path === routePath ? styles.navActive : ""}`}
              onClick={(event) => { if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey && event.button === 0) { event.preventDefault(); navigate(path); } }}>
              <Icon size={18} aria-hidden="true" />
              <span><strong>{label}</strong><small>{description}</small></span>
              {path === routePath ? <ChevronRight size={14} aria-hidden="true" /> : null}
            </a>)}
          </div>)}
        </nav>
        <div className={styles.context}><ShieldCheck size={17} aria-hidden="true" /><div><strong>{projectName}</strong><p>Project access is scoped. Some configuration applies to the whole instance.</p></div></div>
      </aside>
      <div className={styles.content} key={routePath}>
        <p className={styles.breadcrumb}>Settings <ChevronRight size={12} aria-hidden="true" /> <span>{selected?.label || "Configuration"}</span></p>
        {routePath === "/settings/social" && !socialEnabled ? null : children}
      </div>
    </div>
  </div>;
}
