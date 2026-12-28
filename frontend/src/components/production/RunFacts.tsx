import { useState } from "react";
import { BellRing, ExternalLink, ListChecks, RotateCcw } from "lucide-react";
import { attentionApi, type RunFacts, type WaitingItem } from "../../api/attentionClient";
import { describeApiError } from "../../api/client";
import { absoluteTime, relativeTime } from "../../lib/time";
import { Badge, Button, Cluster, CodeBlock, KeyValue, Note, Split, Surface, Text, useToast } from "../ui";
import styles from "./RunFacts.module.css";

function When({ seconds }: { seconds: number }) { return <time title={absoluteTime(seconds)}>{relativeTime(seconds)}</time>; }

/** What failed, why, and what to do: the same words as the failure message in chat. */
export function RunFailureCard({ facts, busy, onRetry, onRestart, onOpenItems }: {
  facts: RunFacts; busy: boolean; onRetry: () => void; onRestart: () => void; onOpenItems?: () => void;
}) {
  const failure = facts.failure;
  if (!failure) return null;
  const partial = facts.status === "done_with_errors";
  const technical = [failure.technical, failure.job_said ? `The job said: ${failure.job_said}` : "", failure.operation ? `Operation: ${failure.operation}` : ""].filter(Boolean).join("\n\n");
  return <Surface as="section" aria-label="What went wrong">
    <Split><h2 className={styles.title}>{partial ? "What did not finish" : failure.expired ? "Nobody answered in time" : "What went wrong"}</h2>{failure.expired ? <Badge tone="warning">Nothing is broken</Badge> : null}</Split>
    <KeyValue items={[
      { label: "Step", value: failure.step },
      ...(failure.about ? [{ label: "About", value: failure.about }] : []),
      { label: "Why", value: failure.reason },
      ...(failure.published ? [{ label: "Published?", value: failure.published }] : []),
      { label: "What to do", value: <strong>{failure.next_step}</strong> },
    ]} />
    {facts.held ? <Note tone="warning">This run is on hold. Release it first, then retry.</Note> : failure.can_retry || failure.can_restart || onOpenItems ? <Cluster>
      {onOpenItems ? <Button onClick={onOpenItems} icon={<ListChecks size={16} />}>Open items</Button> : null}
      {failure.can_retry ? <Button onClick={onRetry} busy={busy} icon={<RotateCcw size={16} />}>{failure.retry_label}</Button> : null}
      {failure.can_restart ? <Button variant="secondary" onClick={onRestart} busy={busy}>Restart run</Button> : null}
    </Cluster> : null}
    {technical ? <details className={styles.technical}><summary>Technical details</summary><CodeBlock value={technical} label="Technical details of the failure" /></details> : null}
  </Surface>;
}

const CHAT_STATE: Record<WaitingItem["chat_state"], string> = {
  "": "", sent: "The question is open in Telegram. Use the buttons on that message; it cannot be answered here.",
  sending: "The question is on its way to Telegram.",
  not_sent: "The question is not in Telegram at the moment. Lynewright sends it again by itself.",
  no_chat: "No Telegram chat is linked to this project, so nobody was asked. Link one in Settings, Telegram.",
};

/** A question that belongs to chat. This view never answers it: it shows the way there and can point to it once more. */
export function TelegramQuestion({ item, onReminded }: { item: WaitingItem; onReminded?: () => void }) {
  const { addToast } = useToast();
  const [busy, setBusy] = useState(false);
  async function remind() {
    setBusy(true);
    try { await attentionApi.remind(item.run_id); addToast({ tone: "success", message: "Reminder sent. Look in Telegram." }); onReminded?.(); }
    catch (caught) { addToast({ tone: "danger", message: describeApiError(caught, "The reminder could not be sent.") }); }
    finally { setBusy(false); }
  }
  return <Surface as="section" aria-label="Answer in Telegram">
    <h2 className={styles.title}>Answer in Telegram</h2>
    <p className={styles.text}>{CHAT_STATE[item.chat_state] || CHAT_STATE.sent}</p>
    {item.sent_at || item.expires_at ? <Text as="p" className={styles.text}>{item.sent_at ? <>Sent <When seconds={item.sent_at} />. </> : null}{item.expires_at ? <>Closes <When seconds={item.expires_at} />.</> : item.kind === "assistant" ? null : "It stays open until you answer."}</Text> : null}
    <Cluster>
      {item.chat_url ? <a className={styles.chatLink} href={item.chat_url} target="_blank" rel="noreferrer"><ExternalLink size={16} aria-hidden="true" />Open Telegram</a> : null}
      {item.can_remind ? <Button variant="secondary" busy={busy} icon={<BellRing size={16} />} onClick={() => void remind()}>Send a reminder</Button> : null}
    </Cluster>
  </Surface>;
}
