export type SettingsPanel = "providers" | "operator" | "telegram" | "logs" | "users" | "assistants" | "credentials" | "media" | "resources" | "limits" | "social" | "health" | "projects";
export type AreaPage = "start" | "apps" | "overview" | "lines" | "runs" | "reviews" | "integrations" | "catalogue" | "settings" | "operator" | "telegram" | "logs" | "users" | "assistants" | "credentials" | "media" | "resources" | "limits" | "social" | "account" | "oauth" | "design" | "help" | "health" | "projects";

export const PRIMARY_NAV: Array<{ page: AreaPage; path: string; label: string }> = [
  { page: "start", path: "/start", label: "Start" },
  { page: "overview", path: "/overview", label: "Overview" },
  { page: "lines", path: "/lines", label: "Lines" },
  { page: "apps", path: "/apps", label: "Apps" },
  { page: "runs", path: "/runs", label: "Runs" },
  { page: "reviews", path: "/reviews", label: "Reviews" },
  { page: "integrations", path: "/integrations", label: "Integrations" },
  { page: "catalogue", path: "/catalogue", label: "Catalogue" },
  { page: "settings", path: "/settings", label: "Settings" },
];
/** “Start” comes first for people who have nothing yet. Later it moves behind the areas that they use every day. */
export function orderedNav<Item extends { page: AreaPage }>(items: Item[], isNew: boolean): Item[] {
  const start = items.filter((item) => item.page === "start");
  const others = items.filter((item) => item.page !== "start");
  if (isNew) return [...start, ...others];
  const before = others.findIndex((item) => item.page === "settings");
  return before < 0 ? [...others, ...start] : [...others.slice(0, before), ...start, ...others.slice(before)];
}
export const GUIDE_NAV: { page: AreaPage; path: string; label: string } = { page: "help", path: "/help", label: "Help" };
export function helpPath(topic: string): string { return `${GUIDE_NAV.path}?topic=${encodeURIComponent(topic)}`; }
/** Which help topic the "?" above each page opens. */
export const TOPIC_BY_PAGE: Partial<Record<AreaPage, string>> = {
  overview: "what-needs-me", lines: "changing-safely", runs: "run-failed", reviews: "approvals",
  integrations: "runner-storage", catalogue: "adding-software", settings: "ai-providers",
  telegram: "approvals", social: "publishing-accounts", assistants: "publishing-accounts",
  resources: "runner-storage", health: "what-needs-me", projects: "projects",
};
export const SETTINGS_NAV: Array<{ page: AreaPage; path: string; label: string }> = [
  { page: "settings", path: "/settings", label: "AI providers" },
  { page: "operator", path: "/settings/operator", label: "Operator" },
  { page: "telegram", path: "/settings/telegram", label: "Telegram" },
  { page: "logs", path: "/settings/logs", label: "Application logs" },
];
export const ADMIN_SETTINGS_NAV: { page: AreaPage; path: string; label: string } = {
  page: "users", path: "/settings/users", label: "Users",
};
export const ADMIN_ASSISTANTS_NAV: { page: AreaPage; path: string; label: string } = {
  page: "assistants", path: "/settings/assistants", label: "Assistants",
};
export const ADMIN_SETTINGS_EXTRA_NAV: Array<{ page: AreaPage; path: string; label: string }> = [
  { page: "social", path: "/settings/social", label: "Social accounts" },
  { page: "health", path: "/settings/health", label: "Health" },
  { page: "projects", path: "/settings/projects", label: "Projects" },
  { page: "credentials", path: "/settings/credentials", label: "Credentials" },
  { page: "media", path: "/settings/media", label: "Media" },
  { page: "resources", path: "/settings/resources", label: "Resource limits" },
  { page: "limits", path: "/settings/limits", label: "Limits" },
];
export function settingsPath(section: SettingsPanel): string {
  return section === "providers" ? "/settings" : `/settings/${section}`;
}

export const SETTINGS_ADVANCED_DRAWERS = [{ id: "provider-status", label: "Provider status", hint: "Connection diagnostics" }] as const;
