import { useCallback, useEffect, useState } from "react";
import { assistantsApi, type Approval } from "../../api/assistantsClient";
import { api, ApiError, describeApiError, getActiveTenantId } from "../../api/client";
import type { WaitingItem } from "../../api/attentionClient";
import { confirmAction } from "../../context/ConfirmContext";
import { epochOf } from "../../lib/assistantDates";
import { absoluteTime, relativeTime } from "../../lib/time";
import { Button, FormField, KeyValue, Textarea, useToast } from "../ui";
import styles from "./AssistantQuestion.module.css";

const ADMIN_ROLES = new Set(["admin", "owner"]);

const time = (value: string | null) => {
  const seconds = epochOf(value);
  return seconds === null ? "—" : <time title={absoluteTime(seconds)}>{relativeTime(seconds)}</time>;
};

/** One assistant's question in full, with the answer buttons where the server allows an answer here. */
export function AssistantQuestion({ item, onAnswered, onClosed }: { item: WaitingItem; onAnswered: () => void; onClosed: () => void }) {
  const [question, setQuestion] = useState<Approval | null | undefined>(undefined);
  const [admin, setAdmin] = useState(true);
  const [note, setNote] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const { addToast } = useToast();

  const load = useCallback(async () => {
    setError("");
    try {
      const found = (await assistantsApi.approvals("waiting", 200)).find((entry) => entry.id === item.id) ?? null;
      setQuestion(found);
      if (!found) onClosed();
    } catch (caught) { setError(describeApiError(caught, "The question could not be loaded.")); }
  // The list behind this view refreshes by itself; only another question loads again.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [item.id]);
  useEffect(() => { void load(); }, [load]);
  useEffect(() => {
    let current = true;
    // Only used to hide buttons that would be refused; the server decides.
    api.me().then((me) => {
      const tenant = me.tenants.find((entry) => entry.id === (getActiveTenantId() || me.active_tenant_id)) ?? me.tenants[0];
      if (current && tenant) setAdmin(ADMIN_ROLES.has(tenant.role));
    }).catch(() => undefined);
    return () => { current = false; };
  }, []);

  async function answer(decision: "approve" | "reject") {
    if (!question) return;
    const approving = decision === "approve";
    if (!(await confirmAction({
      title: approving ? "Approve this request?" : "Refuse this request?",
      message: approving ? `${question.assistant} may then do what is described, once.` : `${question.assistant} is told no and must not do it another way.`,
      confirmLabel: approving ? "Approve" : "Refuse", tone: approving ? "default" : "danger",
    }))) return;
    setBusy(true); setError("");
    try {
      await assistantsApi.answer(question.id, decision, approving ? "" : note);
      addToast({ tone: "success", message: approving ? "Approved." : "Refused." });
      onAnswered();
    } catch (caught) {
      setError(caught instanceof ApiError && caught.status === 409 ? "Someone already answered this question, or it ended. Nothing else was changed."
        : describeApiError(caught, "Your answer could not be saved."));
      if (caught instanceof ApiError && caught.status === 409) { setQuestion(null); onClosed(); }
    } finally { setBusy(false); }
  }

  if (error && question === undefined) return <div className={styles.question}><p role="alert" className={styles.error}>{error}</p><Button variant="secondary" onClick={() => void load()}>Try again</Button></div>;
  if (question === undefined) return <p role="status">Loading the question…</p>;
  if (question === null) return <div className={styles.question}>{error ? <p role="alert" className={styles.error}>{error}</p> : null}<p role="status">This question is closed. It was answered or its time ran out.</p></div>;
  return <div className={styles.question}>
    <p className={styles.text}>{question.question}</p>
    <KeyValue items={[{ label: "Asked by", value: question.assistant }, { label: "Asked", value: time(question.asked_at) }, { label: "Open until", value: time(question.open_until) }]} />
    {error ? <p role="alert" className={styles.error}>{error}</p> : null}
    {!question.can_answer_here ? <>
      <p>{question.why_not}</p>
      {item.chat_url ? <a href={item.chat_url} target="_blank" rel="noreferrer">Open the chat</a> : null}
    </> : !admin ? <p>Only an administrator can answer this question.</p> : <>
      <FormField label="If you refuse, tell the assistant why (optional)" htmlFor="assistant-refusal-note">
        <Textarea id="assistant-refusal-note" rows={2} maxLength={500} value={note} onChange={(event) => setNote(event.target.value)} />
      </FormField>
      <div className={styles.actions}>
        <Button variant="primary" busy={busy} onClick={() => void answer("approve")}>Approve</Button>
        <Button variant="danger" disabled={busy} onClick={() => void answer("reject")}>Refuse</Button>
      </div>
    </>}
  </div>;
}
