import { Banner, Button, Checkbox, FormField, LogoMark, Select } from "../components/ui";
import { assistantsApi, type PermissionGuide } from "../api/assistantsClient";
import { changesThings, PermissionPicker } from "../components/settings/PermissionPicker";
import { dayText, epochOf } from "../lib/assistantDates";
import { relativeTime } from "../lib/time";
import { ShieldCheck } from "lucide-react";
import styles from "./McpOAuthConsent.module.css";
import { useCallback, useEffect, useState } from "react";
import {
  api,
  ApiError,
  setSessionToken,
  type MCPOAuthRequestInfo,
} from "../api/client";

type Props = { requestId: string | null };

function describeRequestError(error: unknown): string {
  if (error instanceof ApiError && error.status === 403) {
    return "Only an active platform administrator can approve this platform-wide connection.";
  }
  if (error instanceof ApiError && error.status === 410) {
    return "This request expired. Return to your MCP client and start the connection again.";
  }
  if (error instanceof ApiError && error.status === 409) {
    return "This request was already decided. Return to your MCP client to continue.";
  }
  return error instanceof Error ? error.message : "Could not load this authorization request.";
}

export default function McpOAuthConsent({ requestId }: Props) {
  const [request, setRequest] = useState<MCPOAuthRequestInfo | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [confirmWrites, setConfirmWrites] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [guide, setGuide] = useState<PermissionGuide | null>(null);
  const [guideError, setGuideError] = useState("");
  const [replaces, setReplaces] = useState("");
  const actionCount = guide ? selected.filter((scope) => changesThings(guide, scope)).length : 0;
  const writesSelected = actionCount > 0;
  const earlier = request?.replaceable_connections ?? [];
  const replaced = earlier.find((item) => item.id === replaces);

  const loadGuide = useCallback(async () => {
    setGuideError("");
    try { setGuide(await assistantsApi.permissionGuide()); }
    catch (reason) { setGuideError(describeRequestError(reason)); }
  }, []);
  useEffect(() => { if (requestId) void loadGuide(); }, [requestId, loadGuide]);

  useEffect(() => {
    document.title = "MCP access · Lynewright";
  }, []);

  useEffect(() => {
    setRequest(null); setSelected([]); setConfirmWrites(false); setError(""); setReplaces("");
    if (!requestId) {
      setError("This authorization link is incomplete. Return to your MCP client and try again.");
      return;
    }
    let cancelled = false;
    api.getMcpOAuthRequest(requestId)
      .then((result) => {
        if (cancelled) return;
        setRequest(result);
        setSelected(result.default_scopes);
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(describeRequestError(reason));
      });
    return () => { cancelled = true; };
  }, [requestId]);

  function selectScopes(scopes: string[]) {
    setConfirmWrites(false);
    setSelected(scopes);
  }

  /** Choosing an earlier connection starts from what it could do, as far as this app asks for it. */
  function chooseReplaced(id: string) {
    setReplaces(id);
    const before = earlier.find((item) => item.id === id);
    if (request) selectScopes(before ? before.preselected_scopes : request.default_scopes);
  }

  async function finish(approved: boolean) {
    if (!requestId || busy || (approved && (!guide || !selected.length || (writesSelected && !confirmWrites)))) return;
    setBusy(true);
    setError("");
    try {
      const result = await api.decideMcpOAuthRequest(requestId, {
        approved,
        scopes: approved ? selected : [],
        confirm_writes: approved && confirmWrites,
        ...(approved && replaces ? { replaces_connection_id: replaces } : {}),
      });
      // Authorization codes are returned only to this previously validated
      // callback. The Lynewright dashboard session remains in the Authorization
      // header and is never placed into the redirect URL.
      window.location.assign(result.redirect_to);
    } catch (reason) {
      setError(reason instanceof ApiError && reason.status === 409 ? reason.message : describeRequestError(reason));
      setBusy(false);
    }
  }

  async function switchAccount() {
    try {
      await api.logout();
    } catch {
      // Clearing the local session also works when the account is already expired.
    }
    setSessionToken("");
    window.location.reload();
  }

  const canApprove = Boolean(request && guide && selected.length && (!writesSelected || confirmWrites) && !busy);

  return (
    <main className={styles.screen}>
      <section className={styles.card} aria-labelledby="mcp-oauth-title">
        <header className={styles.header}>
          <div className={styles.brand}><LogoMark size={28} decorative /><strong>Lynewright</strong><span>Secure connection</span></div>
          <h1 id="mcp-oauth-title">Connect {request?.application_name || "an MCP application"}</h1>
          <p>Choose what this application can access in Lynewright.</p>
        </header>

        {error ? <Banner tone="danger" title="Connection needs attention">
          <p>{error}</p>
          {error.includes("platform administrator") ? (
            <Button variant="secondary" type="button" disabled={busy} onClick={() => void switchAccount()}>
              Switch account
            </Button>
          ) : null}
        </Banner> : null}

        {!request && !error ? <p role="status">Loading authorization request…</p> : null}
        {request ? (
          <>
            <dl className={styles.identity}>
              <div><dt>Application</dt><dd>{request.application_name}</dd></div>
              <div className={styles.callback}><dt>Returns to</dt><dd>{request.redirect_origin}</dd></div>
              <div><dt>Signed in as</dt><dd>{request.account_email}</dd></div>
            </dl>
            <div className={styles.notice}><ShieldCheck size={20} aria-hidden="true" /><div>
              <strong>Access applies across the platform</strong>
              <p>The application name is supplied by its developer and is not verified. Grant only the permissions you intend to share.</p>
            </div></div>
            {earlier.length ? <section className={styles.replace} aria-labelledby="mcp-oauth-replace">
              <h2 id="mcp-oauth-replace">This replaces an earlier connection</h2>
              <p>If you are connecting an app again, choose its earlier connection. That one is signed out for good. Names are not verified, so check the address and the dates.</p>
              <FormField label="Earlier connection to replace" htmlFor="mcp-oauth-replaces">
                <Select id="mcp-oauth-replaces" value={replaces} disabled={busy} onChange={(event) => chooseReplaced(event.target.value)}>
                  <option value="">None, keep them all</option>
                  {earlier.map((item) => <option key={item.id} value={item.id}>{item.application_name}, connected {dayText(epochOf(item.created_at))}</option>)}
                </Select>
              </FormField>
              {replaced ? <p role="status">{replaced.application_name} at {replaced.redirect_origins.join(", ")}. {replaced.last_used_at ? `Last used ${relativeTime(replaced.last_used_at)}.` : "Never used."} Its permissions that this app asks for are now selected below.</p> : null}
            </section> : null}
            <fieldset className={styles.permissions} disabled={busy}>
              <legend>Permissions requested</legend>
              <p className={styles.help}>Read permissions are selected by default. Pick a ready-made choice, or expand an area to review single permissions.</p>
              {guide ? <PermissionPicker guide={guide} scopes={request.requested_scopes} selected={selected} onChange={selectScopes} disabled={busy} />
                : guideError ? <div role="alert"><p className={styles.help}>The permission descriptions could not be loaded, so access cannot be allowed yet. {guideError}</p><Button variant="secondary" type="button" onClick={() => void loadGuide()}>Try again</Button></div>
                  : <p role="status">Loading permission descriptions…</p>}
            </fieldset>

            {writesSelected ? <div className={styles.confirmation}>
              <strong>{actionCount} action {actionCount === 1 ? "permission" : "permissions"} selected</strong>
              <p>These permissions can change data, run work, or use connected services.</p>
              <Checkbox checked={confirmWrites} disabled={busy} onChange={(event) => setConfirmWrites(event.target.checked)} label="I understand these selected permissions can change data or settings across the platform." />
            </div> : null}
            <footer className={styles.footer}>
              <div><strong>{selected.length} permissions selected</strong><p>{!selected.length ? "Select at least one permission to continue." : writesSelected && !confirmWrites ? "Confirm action access above to continue." : "You can revoke this connection in Settings > External assistants."}</p></div>
              <div className={styles.footerActions}>
                <Button variant="secondary" disabled={busy} onClick={() => void finish(false)}>Cancel</Button>
                <Button variant="primary" disabled={!canApprove} busy={busy} onClick={() => void finish(true)}>Allow access</Button>
              </div>
            </footer>
          </>
        ) : null}
      </section>
    </main>
  );
}
