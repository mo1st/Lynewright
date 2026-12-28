import { useCallback, useEffect, useState } from "react";
import { assistantsApi, type PermissionGuide, type PermissionHistory } from "../../api/assistantsClient";
import { api, ApiError, describeApiError, type MCPOAuthConnection } from "../../api/client";
import { absoluteTime } from "../../lib/time";
import { Button, Checkbox, Dialog } from "../ui";
import { changesThings, PermissionPicker } from "./PermissionPicker";
import styles from "./AssistantsPanel.module.css";

/** Every permission the guide lists, plus any the connection already holds that it does not. */
function allScopes(guide: PermissionGuide, held: string[]): string[] {
  const known = guide.areas.flatMap((area) => area.permissions.map((item) => item.id));
  return [...known, ...held.filter((scope) => !known.includes(scope))];
}

export function PermissionsDialog({ connection, guide, onClose, onSaved, onStale }: {
  connection: MCPOAuthConnection; guide: PermissionGuide; onClose: () => void;
  onSaved: (connection: MCPOAuthConnection) => void; onStale: (connection: MCPOAuthConnection | null) => void;
}) {
  const [current, setCurrent] = useState(connection.approved_scopes);
  const [selected, setSelected] = useState(connection.approved_scopes);
  const [confirmed, setConfirmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const added = selected.filter((scope) => !current.includes(scope));
  const removed = current.filter((scope) => !selected.includes(scope));
  const addedActions = added.filter((scope) => changesThings(guide, scope));
  const scopes = allScopes(guide, current);
  const locked = connection.can_add_permissions === false ? new Set(scopes.filter((scope) => !current.includes(scope))) : undefined;

  function change(next: string[]) { setSelected(next); setConfirmed(false); }

  async function save() {
    setBusy(true); setError("");
    try {
      onSaved(await assistantsApi.changePermissions(connection.id, { scopes: selected, current_scopes: current, confirm_writes: addedActions.length > 0 && confirmed }));
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 409) {
        try {
          const fresh = (await api.listMcpOAuthConnections()).connections.find((item) => item.id === connection.id) ?? null;
          onStale(fresh);
          if (fresh && !fresh.revoked_at) {
            setCurrent(fresh.approved_scopes); setSelected(fresh.approved_scopes); setConfirmed(false);
            setError("Someone changed these permissions while this was open. They are shown as they are now. Make your change again and save.");
          } else { setError("This connection was revoked in the meantime. Nothing was changed."); setSelected(current); }
        } catch (again) { setError(describeApiError(again, "This page is out of date. Close this window and refresh.")); }
      } else setError(describeApiError(caught, "Permissions could not be saved."));
    } finally { setBusy(false); }
  }

  return <Dialog open title={`Permissions of ${connection.application_name}`} description="Choose what this assistant may do. Changes apply at once." onClose={() => { if (!busy) onClose(); }}>
    <div className={styles.form}>
      {connection.can_add_permissions === false ? <p className={styles.muted}>This assistant works for another person. You can take permissions away, but only they can add them.</p> : null}
      <PermissionPicker guide={guide} scopes={scopes} selected={selected} onChange={change} disabled={busy} locked={locked} />
      {added.length || removed.length ? <p role="status">{added.length} added, {removed.length} removed.</p> : null}
      {addedActions.length ? <div className={styles.confirm}>
        <strong>You are adding {addedActions.length === 1 ? "1 permission" : `${addedActions.length} permissions`} that can change things</strong>
        <Checkbox checked={confirmed} disabled={busy} onChange={(event) => setConfirmed(event.target.checked)} label="I understand this assistant will be able to change data, run work or use connected services." />
      </div> : null}
      {error ? <p role="alert" className={styles.error}>{error}</p> : null}
      {!selected.length ? <p className={styles.muted}>Keep at least one permission. To remove them all, revoke the connection instead.</p> : null}
      <footer className={styles.dialogActions}>
        <Button variant="secondary" type="button" disabled={busy} onClick={onClose}>Close</Button>
        <Button variant="primary" type="button" busy={busy} disabled={!selected.length || (!added.length && !removed.length) || (addedActions.length > 0 && !confirmed)} onClick={() => void save()}>Save permissions</Button>
      </footer>
    </div>
  </Dialog>;
}

const ACTIONS: Record<string, string> = {
  permissions_changed: "Permissions changed", replaced: "Took the place of an earlier connection",
  signed_out_after_reuse: "Signed out for safety: an old sign-in was used again",
};

export function HistoryDialog({ connection, guide, onClose }: { connection: MCPOAuthConnection; guide: PermissionGuide | null; onClose: () => void }) {
  const [changes, setChanges] = useState<PermissionHistory[] | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(async () => {
    setError("");
    try { setChanges((await assistantsApi.history(connection.id)).changes); }
    catch (caught) { setError(describeApiError(caught, "The history could not be loaded.")); }
  }, [connection.id]);
  useEffect(() => { void load(); }, [load]);
  const names = new Map(guide?.areas.flatMap((area) => area.permissions.map((item) => [item.id, `${area.label}: ${item.label}`] as const)));
  const list = (scopes: string[]) => scopes.map((scope) => names.get(scope) ?? scope).join("; ");
  return <Dialog open title={`Changes to ${connection.application_name}`} onClose={onClose}>
    <div className={styles.form}>
      {error ? <><p role="alert" className={styles.error}>{error}</p><Button variant="secondary" onClick={() => void load()}>Try again</Button></>
        : changes === null ? <p role="status">Loading changes…</p>
          : changes.length === 0 ? <p>No changes since it was connected.</p>
            : <ul className={styles.plainList}>{changes.map((change, index) => <li className={styles.plan} key={`${change.changed_at}-${index}`}>
              <strong>{ACTIONS[change.action] ?? "Changed"}</strong>
              <p className={styles.muted}>{absoluteTime(change.changed_at)}{change.changed_by ? ` by ${change.changed_by}` : ""}</p>
              {change.added.length ? <p>Added: {list(change.added)}</p> : null}
              {change.removed.length ? <p>Removed: {list(change.removed)}</p> : null}
            </li>)}</ul>}
      <footer className={styles.dialogActions}><Button variant="secondary" onClick={onClose}>Close</Button></footer>
    </div>
  </Dialog>;
}
