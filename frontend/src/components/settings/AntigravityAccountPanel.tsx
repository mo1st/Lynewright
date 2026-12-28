import { useEffect, useState } from "react";
import { apiRequest } from "../../api/client";
import { confirmAction } from "../../context/ConfirmContext";
import { Banner, Button, FormField, Input } from "../ui";
import styles from "./Settings.module.css";

type Account = { logged_in: boolean };
type SignIn = { flow_id: string; state: string; verification_url?: string; error?: string; expires_in: number };
const base = "/api/ai/providers/antigravity/auth";
const message = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback);

/** Google-account sign-in for Antigravity: open Google's page, then paste the code it shows. */
export function AntigravityAccountPanel() {
  const [account, setAccount] = useState<Account | null>(null);
  const [flow, setFlow] = useState<SignIn | null>(null);
  const [code, setCode] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    apiRequest<Account>(base)
      .then((value) => { if (active) setAccount(value); })
      .catch((reason) => { if (active) setError(message(reason, "Could not read the Antigravity sign-in.")); });
    return () => { active = false; };
  }, []);

  async function start() {
    setBusy(true); setError(""); setCode("");
    try { setFlow(await apiRequest<SignIn>(`${base}/begin`, { method: "POST" })); }
    catch (reason) { setError(message(reason, "Could not start the Antigravity sign-in.")); }
    finally { setBusy(false); }
  }

  async function submit() {
    if (!flow) return;
    setBusy(true); setError("");
    try {
      const value = await apiRequest<SignIn>(`${base}/code`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ flow_id: flow.flow_id, code: code.trim() }),
      });
      setFlow(value);
      if (value.state === "completed") { setAccount({ logged_in: true }); setCode(""); }
      else setError(value.error || "Google did not accept the code. Start the sign-in again.");
    } catch (reason) { setError(message(reason, "Could not finish the sign-in.")); }
    finally { setBusy(false); }
  }

  async function signOut() {
    if (!(await confirmAction({
      title: "Sign this server out of Antigravity?",
      message: "Antigravity steps stop working until you sign in again. A sign-out is refused while a generation is running.",
      confirmLabel: "Sign out", tone: "danger",
    }))) return;
    setBusy(true); setError("");
    try { setAccount(await apiRequest<Account>(`${base}/logout`, { method: "POST" })); setFlow(null); }
    catch (reason) { setError(message(reason, "Could not sign out of Antigravity.")); }
    finally { setBusy(false); }
  }

  const waiting = flow?.state === "pending" && Boolean(flow.verification_url);
  return <div className={`${styles.wide} ${styles.stack}`}>
    {error ? <Banner tone="warning" title="Antigravity sign-in needs attention">{error}</Banner> : null}
    {account?.logged_in ? <>
      <Banner tone="info">Antigravity is signed in on this server with your Google account. Load models, choose one, then save the provider.</Banner>
      <div className={styles.actions}><Button variant="secondary" busy={busy} onClick={() => void signOut()}>Sign out to switch account</Button></div>
    </> : waiting ? <>
      <p className={styles.note}>
        1. <a href={flow!.verification_url} target="_blank" rel="noreferrer noopener">Open Google's sign-in page</a> and sign in with your Google account.<br />
        2. Google then shows a code. Paste it here and press <strong>Finish sign-in</strong>.
      </p>
      <FormField label="Code from Google" htmlFor="ag-code">
        <Input id="ag-code" autoComplete="off" spellCheck={false} value={code} onChange={(event) => setCode(event.target.value)} />
      </FormField>
      <div className={styles.actions}>
        <Button busy={busy} disabled={code.trim().length < 8} onClick={() => void submit()}>Finish sign-in</Button>
        <Button variant="secondary" disabled={busy} onClick={() => void start()}>Start again</Button>
      </div>
    </> : <>
      <p className={styles.note}>
        Uses your Google account's Antigravity models (Gemini, Claude, GPT-OSS). Every agent tool — files, web pages,
        commands — is turned off; the model only returns the requested JSON.
      </p>
      <div className={styles.actions}><Button variant="secondary" busy={busy} onClick={() => void start()}>Sign in with Google</Button></div>
    </>}
  </div>;
}
