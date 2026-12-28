import { useEffect, useState } from "react";
import { apiRequest } from "../../api/client";
import { confirmAction } from "../../context/ConfirmContext";
import { Banner, Button } from "../ui";
import styles from "./Settings.module.css";

type Account = { logged_in: boolean };
type LoginFlow = { flow_id: string; state: string; verification_url?: string; user_code?: string; expires_in: number };
const base = "/api/ai/providers/codex/auth";

export function CodexAccountPanel() {
  const [account, setAccount] = useState<Account | null>(null);
  const [flow, setFlow] = useState<LoginFlow | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let active = true;
    apiRequest<Account>(base).then((value) => { if (active) setAccount(value); }).catch((reason) => { if (active) setError(reason instanceof Error ? reason.message : "Could not read Codex account status."); });
    return () => { active = false; };
  }, []);
  useEffect(() => {
    if (!flow || flow.state !== "pending") return;
    let active = true;
    const timer = window.setInterval(() => {
      apiRequest<LoginFlow>(`${base}/device/${encodeURIComponent(flow.flow_id)}`).then((value) => {
        if (!active) return;
        setFlow(value);
        if (value.state === "completed") setAccount({ logged_in: true });
      }).catch((reason) => { if (active) setError(reason instanceof Error ? reason.message : "Could not check sign-in progress."); });
    }, 3000);
    return () => { active = false; window.clearInterval(timer); };
  }, [flow?.flow_id, flow?.state]);
  async function signIn() {
    setBusy(true); setError("");
    try { setFlow(await apiRequest<LoginFlow>(`${base}/device`, { method: "POST" })); }
    catch (reason) { setError(reason instanceof Error ? reason.message : "Could not start Codex sign-in."); }
    finally { setBusy(false); }
  }
  async function signOut() {
    if (!(await confirmAction({
      title: "Sign this server out of Codex?",
      message: "AI steps stop working until you sign in again, for example with another ChatGPT account. A sign-out is refused while a generation is running.",
      confirmLabel: "Sign out", tone: "danger",
    }))) return;
    setBusy(true); setError("");
    try {
      setAccount(await apiRequest<Account>(`${base}/logout`, { method: "POST" }));
      setFlow(null);
    }
    catch (reason) { setError(reason instanceof Error ? reason.message : "Could not sign out of Codex."); }
    finally { setBusy(false); }
  }
  return <div className={`${styles.wide} ${styles.stack}`}>
    {error ? <Banner tone="warning" title="Codex account needs attention">{error}</Banner> : null}
    {account?.logged_in ? <>
      <Banner tone="info">Codex is signed in on this server. Load models, choose one, then save the provider.</Banner>
      <div className={styles.actions}><Button variant="secondary" busy={busy} onClick={() => void signOut()}>Sign out to switch account</Button></div>
    </> : <>
      <p className={styles.note}>Sign in to your ChatGPT account for this Lynewright server. Your local Codex sign-in is separate.</p>
      <div className={styles.actions}><Button variant="secondary" busy={busy} disabled={flow?.state === "pending"} onClick={() => void signIn()}>Sign in to Codex</Button></div>
    </>}
    {flow?.state === "pending" ? <Banner tone="info" title="Finish signing in">
      {flow.user_code ? <p>Your one-time code: <strong>{flow.user_code}</strong></p> : <p role="status">Preparing your sign-in link…</p>}
      {flow.verification_url?.startsWith("https://auth.openai.com/") ? <a href={flow.verification_url} target="_blank" rel="noopener noreferrer">Open OpenAI sign-in</a> : null}
      <p>Enter the code on OpenAI’s page. This panel will update when sign-in finishes.</p>
    </Banner> : null}
    {flow && ["failed", "expired"].includes(flow.state) ? <Banner tone="warning">Sign-in {flow.state}. You can start again.</Banner> : null}
  </div>;
}
