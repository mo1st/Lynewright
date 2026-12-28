import { useEffect, useState } from "react";
import { api } from "../api/client";
import type { AiProviderTestResponse, AiSettingsPayload, AiSettingsRead } from "../types";
import { OperatorSection } from "../components/operator/OperatorSection";
import { TelegramOperatorPanel } from "../components/operator/TelegramOperatorPanel";
import { AiProvidersPanel } from "../components/settings/AiProvidersPanel";
import { UsersPanel } from "../components/settings/UsersPanel";
import { CredentialManagementPanel } from "../components/settings/CredentialManagementPanel";
import { MediaManagementPanel } from "../components/settings/MediaManagementPanel";
import { RuntimeLimitsPanel } from "../components/settings/RuntimeLimitsPanel";
import { ResourceLimitsPanel } from "../components/settings/ResourceLimitsPanel";
import { AssistantsPanel } from "../components/settings/AssistantsPanel";
import { SocialAccountsPanel } from "../components/settings/SocialAccountsPanel";
import type { SettingsPanel } from "../navigation";
import { Button } from "../components/ui";
import { HealthPanel } from "../components/settings/HealthPanel";
import { ProjectsPanel } from "../components/settings/ProjectsPanel";
import styles from "../components/settings/Settings.module.css";

type Props = { panel?: SettingsPanel; currentUserId?: number; projectId?: string };
export default function Settings({ panel = "providers", currentUserId = 0, projectId = "" }: Props) {
  const [savedSettings, setSavedSettings] = useState<AiSettingsRead | null>(null);
  const [testResult, setTestResult] = useState<AiProviderTestResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [openDrawers, setOpenDrawers] = useState<Record<string, boolean>>({});
  const [reload, setReload] = useState(0);
  useEffect(() => {
    if (panel !== "providers") return;
    setLoading(true); setError("");
    let active = true;
    api.getAiSettings().then((value) => { if (active) setSavedSettings(value); }).catch((caught) => { if (active) setError(caught instanceof Error ? caught.message : "AI settings could not be loaded."); }).finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [panel, reload]);
  const test = async (payload: AiSettingsPayload): Promise<AiProviderTestResponse> => {
    setBusy(true); setError("");
    try { const result = await api.testAiSettings(payload); setTestResult(result); return result; }
    finally { setBusy(false); }
  };
  return <div className={styles.stack}>
    {panel === "providers" ? loading ? <p role="status" className={styles.note}>Loading provider settings…</p> : error ? <div className={styles.surface}><p role="alert" className={styles.error}>{error}</p><Button variant="secondary" onClick={() => setReload((value) => value + 1)}>Try again</Button></div> : <AiProvidersPanel busy={busy} onTest={test} savedSettings={savedSettings} onSettingsChange={setSavedSettings} testResult={testResult} openDrawers={openDrawers} onToggleDrawer={(id, open) => setOpenDrawers((current) => ({ ...current, [id]: open }))} /> : null}
    {panel === "operator" ? <OperatorSection view="operator" /> : null}
    {panel === "telegram" ? <TelegramOperatorPanel /> : null}
    {panel === "users" ? <UsersPanel currentUserId={currentUserId} /> : null}
    {panel === "assistants" ? <AssistantsPanel projectId={projectId} /> : null}
    {panel === "credentials" ? <CredentialManagementPanel /> : null}
    {panel === "media" ? <MediaManagementPanel /> : null}
    {panel === "resources" ? <ResourceLimitsPanel /> : null}
    {panel === "limits" ? <RuntimeLimitsPanel /> : null}
    {panel === "social" ? <SocialAccountsPanel /> : null}
    {panel === "health" ? <HealthPanel /> : null}
    {panel === "projects" ? <ProjectsPanel /> : null}
  </div>;
}
