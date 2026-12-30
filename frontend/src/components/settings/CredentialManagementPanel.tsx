import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { api, describeApiError, type CredentialMetadata, type CredentialReference, type CredentialWorkspace } from "../../api/client";
import { Badge, Button, Checkbox, Dialog, FormField, Input, Select, Table, useToast } from "../ui";
import { SettingsSection as Section } from "./SettingsSection";
import styles from "./Settings.module.css";

// An integration that belongs to Lynewright names the credentials it could use. Nothing can be detached there.
const isDeclaration = (item: CredentialReference) => item.consumer === "integration_declaration";

export function CredentialManagementPanel() {
  const { addToast } = useToast();
  const [items, setItems] = useState<CredentialMetadata[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [formOpen, setFormOpen] = useState(false);
  const [target, setTarget] = useState<CredentialMetadata | null>(null);
  const [references, setReferences] = useState<CredentialReference[]>([]);
  const [name, setName] = useState("");
  const [kind, setKind] = useState("token");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [checkingReferences, setCheckingReferences] = useState(false);
  const [referenceCheckFailed, setReferenceCheckFailed] = useState(false);
  const referenceRequest = useRef(0);
  const [sharing, setSharing] = useState<CredentialMetadata | null>(null);
  const [workspaces, setWorkspaces] = useState<CredentialWorkspace[] | null>(null);

  const reload = useCallback(async () => {
    setLoading(true); setError("");
    try { setItems(await api.getCredentials()); }
    catch (caught) { setError(describeApiError(caught, "Credentials could not be loaded.")); }
    finally { setLoading(false); }
  }, []);
  useEffect(() => { void reload(); }, [reload]);

  async function save(event: FormEvent) {
    event.preventDefault(); setBusy(true); setError("");
    try { await api.saveCredential({ name: name.trim(), kind, secret }); setFormOpen(false); setName(""); setSecret(""); await reload(); addToast({ tone: "success", message: "Credential saved. Its secret is not shown again." }); }
    catch (caught) { setError(describeApiError(caught, "Credential could not be saved.")); }
    finally { setBusy(false); }
  }
  const inUse = references.filter((item) => !isDeclaration(item));
  const declared = references.filter(isDeclaration);
  async function openRemove(item: CredentialMetadata) {
    const request = ++referenceRequest.current;
    setTarget(item); setError(""); setReferences([]); setCheckingReferences(true); setReferenceCheckFailed(false);
    try { const result = await api.getCredentialReferences(item.name); if (request === referenceRequest.current) setReferences(result); }
    catch (caught) { if (request === referenceRequest.current) { setReferenceCheckFailed(true); setError(describeApiError(caught, "Credential references could not be checked.")); } }
    finally { if (request === referenceRequest.current) setCheckingReferences(false); }
  }
  async function remove() {
    if (!target || inUse.length || checkingReferences || referenceCheckFailed) return;
    setBusy(true); setError("");
    try { await api.deleteCredential(target.name); setTarget(null); await reload(); addToast({ tone: "success", message: "Credential removed." }); }
    catch (caught) { setError(describeApiError(caught, "Credential could not be removed.")); }
    finally { setBusy(false); }
  }

  async function openSharing(item: CredentialMetadata) {
    setSharing(item); setWorkspaces(null); setError("");
    try { setWorkspaces(await api.getCredentialWorkspaces(item.name)); }
    catch (caught) { setError(describeApiError(caught, "The workspaces could not be loaded.")); }
  }
  async function share() {
    if (!sharing || !workspaces) return;
    setBusy(true); setError("");
    try { await api.saveCredentialWorkspaces(sharing.name, workspaces.filter((item) => item.allowed).map((item) => item.id)); setSharing(null); addToast({ tone: "success", message: "Saved who may use this credential." }); }
    catch (caught) { setError(describeApiError(caught, "This could not be saved.")); }
    finally { setBusy(false); }
  }

  return <div className="page-stack">
    <Section title="Credentials" description="Store named secret references. Secret values are write-only." actions={<Button variant="primary" onClick={() => { setName(""); setSecret(""); setFormOpen(true); }}>Add credential</Button>}>
      {error && !target && !formOpen && !sharing ? <p role="alert" className="form-error">{error}</p> : null}
      <Table label="Stored credentials" rows={items} loading={loading} empty="No credentials stored." getRowKey={(item) => item.name} columns={[
        { key: "name", header: "Name", render: (item) => <strong>{item.name}</strong> },
        { key: "kind", header: "Kind", render: (item) => <Badge tone="neutral">{item.kind || "Token"}</Badge> },
        { key: "updated", header: "Updated", render: (item) => item.updated_at ? new Date(item.updated_at).toLocaleDateString() : "—" },
      ]} rowActions={(item) => <><Button variant="secondary" size="sm" onClick={() => void openSharing(item)}>Who may use it</Button><Button variant="danger" size="sm" onClick={() => void openRemove(item)}>Remove</Button></>} />
    </Section>
    <Dialog open={Boolean(sharing)} title={`Who may use ${sharing?.name ?? "this credential"}?`} description="Administrators of this server always may. In a workspace that you tick here, its own administrators and editors can also connect it to services and apps, also to ones of their own. They can then get to know its value." onClose={() => { if (!busy) setSharing(null); }}>
      <form className="page-stack" onSubmit={(event) => { event.preventDefault(); void share(); }}>
        {error ? <p role="alert" className="form-error">{error}</p> : null}
        {workspaces ? workspaces.map((item) => <Checkbox key={item.id} label={item.name} checked={item.allowed} onChange={(event) => setWorkspaces(workspaces.map((other) => other.id === item.id ? { ...other, allowed: event.target.checked } : other))} />) : error ? null : <p role="status">Loading workspaces…</p>}
        <footer className="dialog-actions"><Button variant="primary" type="submit" busy={busy} disabled={!workspaces}>Save</Button><Button variant="secondary" type="button" disabled={busy} onClick={() => setSharing(null)}>Cancel</Button></footer>
      </form>
    </Dialog>
    <Dialog open={formOpen} title="Add credential" description="Only the named reference is visible after saving. The secret value cannot be retrieved." onClose={() => { if (!busy) { setFormOpen(false); setSecret(""); } }}>
      <form className="page-stack" onSubmit={(event) => void save(event)}>
        {error ? <p role="alert" className="form-error">{error}</p> : null}
        <FormField label="Name" htmlFor="credential-name" required><Input id="credential-name" pattern="[A-Za-z][A-Za-z0-9_.-]{0,127}" value={name} onChange={(event) => setName(event.target.value)} required /></FormField>
        <FormField label="Kind" htmlFor="credential-kind"><Select id="credential-kind" value={kind} onChange={(event) => setKind(event.target.value)}><option value="token">Token</option><option value="api_key">API key</option><option value="password">Password</option><option value="oauth">OAuth</option></Select></FormField>
        <FormField label="Secret value" htmlFor="credential-secret" required><Input id="credential-secret" type="password" autoComplete="new-password" value={secret} onChange={(event) => setSecret(event.target.value)} required /></FormField>
        <footer className="dialog-actions"><Button variant="primary" type="submit" busy={busy}>Save credential</Button><Button variant="secondary" type="button" disabled={busy} onClick={() => { setFormOpen(false); setSecret(""); }}>Cancel</Button></footer>
      </form>
    </Dialog>
    <Dialog open={Boolean(target)} title={`Remove ${target?.name ?? "credential"}?`} description="Credentials are not removed with integrations because they may be shared." onClose={() => setTarget(null)}>
      {target ? <div className="page-stack">
        {error ? <p role="alert" className="form-error">{error}</p> : null}
        {checkingReferences ? <p role="status">Checking where this credential is used…</p> : inUse.length ? <><p>This credential is still used by:</p><ul>{inUse.map((item) => <li key={`${item.consumer}:${item.label}`}>{item.consumer} · {item.label}</li>)}</ul><p>Detach those references before removing it.</p></> : !referenceCheckFailed ? <p>No consumers reference this credential. Its encrypted value will be deleted.</p> : null}
        {declared.length ? <p>These would stop working with it if they are in use: {declared.map((item) => item.label).join(", ")}.</p> : null}
        <footer className={styles.actions}><Button variant="danger" disabled={inUse.length > 0 || checkingReferences || referenceCheckFailed} busy={busy} onClick={() => void remove()}>Remove credential</Button><Button variant="secondary" onClick={() => setTarget(null)}>Cancel</Button></footer>
      </div> : null}
    </Dialog>
  </div>;
}
