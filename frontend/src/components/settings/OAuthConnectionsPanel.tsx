import { useCallback, useEffect, useState } from "react";
import { assistantsApi, type PermissionGuide } from "../../api/assistantsClient";
import { api, describeApiError, type MCPOAuthConnection } from "../../api/client";
import { confirmAction } from "../../context/ConfirmContext";
import { dayText } from "../../lib/assistantDates";
import { relativeTime } from "../../lib/time";
import { Badge, Button, EmptyState, useToast } from "../ui";
import { HistoryDialog, PermissionsDialog } from "./ConnectionDialogs";
import { areasFor } from "./PermissionPicker";
import { SettingsSection } from "./SettingsSection";
import styles from "./AssistantsPanel.module.css";

const STATE = {
  signed_in: ["success", "Signed in"], signed_out: ["warning", "Signed out"],
  revoked: ["neutral", "Revoked"], replaced: ["neutral", "Replaced"],
} as const;

function stateOf(connection: MCPOAuthConnection) {
  return connection.status ?? (connection.revoked_at ? "revoked" : "signed_in");
}

/** What the person needs to know about when this assistant stops working. */
function SignIn({ connection }: { connection: MCPOAuthConnection }) {
  const state = stateOf(connection);
  if (state === "signed_out") return <p className={styles.warning}>It is signed out. Connect it again from the app.</p>;
  if (state !== "signed_in" || !connection.reconnect_by) return null;
  const idle = connection.signed_in_until && connection.signed_in_until < connection.reconnect_by - 86_400 ? connection.signed_in_until : null;
  return <>
    <p className={connection.reconnect_soon ? styles.warning : styles.muted}>
      {connection.reconnect_soon ? "Soon: it must" : "It must"} be connected again by {dayText(connection.reconnect_by)}.
    </p>
    {idle ? <p className={styles.muted}>If it is not used, it signs out on {dayText(idle)}.</p> : null}
  </>;
}

export function OAuthConnectionsPanel() {
  const [connections, setConnections] = useState<MCPOAuthConnection[]>([]);
  const [guide, setGuide] = useState<PermissionGuide | null>(null);
  const [guideError, setGuideError] = useState("");
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState("");
  const [error, setError] = useState("");
  const [editing, setEditing] = useState<MCPOAuthConnection | null>(null);
  const [history, setHistory] = useState<MCPOAuthConnection | null>(null);
  const [showOld, setShowOld] = useState(false);
  const { addToast } = useToast();
  const reload = useCallback(async () => {
    setLoading(true); setError(""); setGuideError("");
    const [list, permissions] = await Promise.allSettled([api.listMcpOAuthConnections(), assistantsApi.permissionGuide()]);
    if (list.status === "fulfilled") setConnections(list.value.connections);
    else setError(describeApiError(list.reason, "OAuth connections could not be loaded."));
    if (permissions.status === "fulfilled") setGuide(permissions.value);
    else setGuideError(describeApiError(permissions.reason, "Permission names could not be loaded. Refresh to edit permissions."));
    setLoading(false);
  }, []);
  useEffect(() => { void reload(); }, [reload]);
  const replace = (next: MCPOAuthConnection) => setConnections((current) => current.map((item) => item.id === next.id ? next : item));

  async function revoke(connection: MCPOAuthConnection) {
    const confirmed = await confirmAction({
      title: `Revoke ${connection.application_name}?`,
      message: "This authorization and its refresh tokens will stop working immediately. The app must request your consent again to reconnect.",
      confirmLabel: "Revoke connection", tone: "danger",
    });
    if (!confirmed) return;
    setBusyId(connection.id); setError("");
    try {
      replace(await api.revokeMcpOAuthConnection(connection.id));
      addToast({ tone: "success", message: "Connection revoked. Reconnect from the app to review fresh permissions." });
    } catch (caught) { setError(describeApiError(caught, "Connection could not be revoked.")); }
    finally { setBusyId(""); }
  }

  const live = connections.filter((item) => !["revoked", "replaced"].includes(stateOf(item)));
  const shown = showOld ? connections : live;
  return <SettingsSection title="Connected assistants" description="Apps such as Claude, Codex and Gemini that you signed in through the browser. They belong to your account across projects." actions={<Button variant="secondary" onClick={() => void reload()} busy={loading}>Refresh connections</Button>}>
    {error ? <p role="alert" className={styles.error}>{error}</p> : null}
    {guideError ? <p role="alert" className={styles.error}>{guideError}</p> : null}
    {shown.length ? <ul className={styles.plainList} aria-label="Connected assistants">{shown.map((connection) => {
      const [tone, label] = STATE[stateOf(connection)];
      const gone = Boolean(connection.revoked_at) || stateOf(connection) === "replaced";
      return <li className={styles.plan} key={connection.id}>
        <div className={styles.clientIdentity}><strong>{connection.application_name}</strong>
          <small><Badge tone={tone}>{label}</Badge>{connection.reconnect_soon ? <Badge tone="warning">Reconnect soon</Badge> : null}{connection.account_email}</small></div>
        <p className={styles.muted}>{connection.last_used_at ? `Last used ${relativeTime(connection.last_used_at)}.` : "Not used yet."}</p>
        <SignIn connection={connection} />
        <details><summary>{connection.approved_scopes.length} permission{connection.approved_scopes.length === 1 ? "" : "s"}</summary>
          <ul>{guide ? areasFor(guide, connection.approved_scopes).map((area) => <li key={area.id}><strong>{area.label}:</strong> {area.permissions.map((item) => item.label).join(", ")}</li>)
            : connection.approved_scopes.map((scope) => <li key={scope}>{scope}</li>)}</ul>
        </details>
        <div className={styles.actions}>
          {!gone ? <Button variant="secondary" size="sm" disabled={!guide || Boolean(busyId)} onClick={() => setEditing(connection)}>Edit permissions</Button> : null}
          <Button variant="ghost" size="sm" onClick={() => setHistory(connection)}>History</Button>
          {!gone ? <Button variant="danger" size="sm" disabled={Boolean(busyId)} busy={busyId === connection.id} onClick={() => void revoke(connection)}>Revoke connection</Button> : null}
        </div>
      </li>;
    })}</ul> : loading ? <p role="status">Loading OAuth connections…</p> : !error ? <EmptyState title="No connected assistants" description="Apps you authorize through browser sign-in will appear here." /> : null}
    {connections.length > live.length ? <Button variant="ghost" size="sm" aria-expanded={showOld} onClick={() => setShowOld((value) => !value)}>{showOld ? "Hide ended connections" : `Show ${connections.length - live.length} ended`}</Button> : null}
    {editing && guide ? <PermissionsDialog connection={editing} guide={guide} onClose={() => setEditing(null)}
      onStale={(fresh) => { if (fresh) replace(fresh); }}
      onSaved={(next) => { replace(next); setEditing(null); addToast({ tone: "success", message: "Permissions saved." }); }} /> : null}
    {history ? <HistoryDialog connection={history} guide={guide} onClose={() => setHistory(null)} /> : null}
  </SettingsSection>;
}
