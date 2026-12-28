import { useCallback, useEffect, useState, type MouseEvent } from "react";
import { assistantsApi, type Approval, type ApprovalState } from "../../api/assistantsClient";
import { describeApiError } from "../../api/client";
import { epochOf } from "../../lib/assistantDates";
import { absoluteTime } from "../../lib/time";
import { navigate } from "../../router";
import { Badge, Button, EmptyState } from "../ui";
import { SettingsSection } from "./SettingsSection";
import styles from "./AssistantsPanel.module.css";

const STATES: Record<ApprovalState, ["success" | "warning" | "danger" | "neutral", string]> = {
  waiting: ["warning", "Waiting"], approved: ["success", "Approved, not used yet"], in_use: ["success", "Being used"],
  used: ["neutral", "Used"], refused: ["danger", "Refused"], expired: ["neutral", "Expired"], cancelled: ["neutral", "Cancelled"],
};
const FIRST_ROWS = 5;

const at = (value: string | null) => absoluteTime(epochOf(value));

function outcomeText(item: Approval): string {
  if (item.state === "used") return item.outcome === "done" ? "The action was carried out." : "The action did not end normally. Check its result.";
  if (item.state === "expired") return item.answered_at ? "The approval ran out before it was used." : "Nobody answered in time.";
  if (item.state === "approved" && item.usable_until) return `Can be used until ${at(item.usable_until)}.`;
  return "";
}

function goToReviews(event: MouseEvent<HTMLAnchorElement>) {
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault(); navigate("/reviews");
}

export function ApprovalHistorySection() {
  const [items, setItems] = useState<Approval[] | null>(null);
  const [error, setError] = useState("");
  const [all, setAll] = useState(false);
  const [busy, setBusy] = useState(false);
  const load = useCallback(async () => {
    setBusy(true); setError("");
    try { setItems(await assistantsApi.approvals(undefined, 50)); }
    catch (caught) { setError(describeApiError(caught, "Recent decisions could not be loaded.")); }
    finally { setBusy(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const waiting = items?.filter((item) => item.state === "waiting").length ?? 0;
  const past = items?.filter((item) => item.state !== "waiting") ?? [];
  return <SettingsSection title="Recent decisions" description="What assistants asked and what became of it." actions={<Button variant="secondary" busy={busy} onClick={() => void load()}>Refresh decisions</Button>}>
    {error ? <p role="alert" className={styles.error}>{error}</p> : null}
    {waiting ? <p><a href="/reviews" onClick={goToReviews}>{waiting === 1 ? "1 question waits" : `${waiting} questions wait`} for an answer</a></p> : null}
    {items === null ? error ? null : <p role="status">Loading decisions…</p> : past.length ? <>
      <ul className={styles.plainList} aria-label="Recent decisions">{(all ? past : past.slice(0, FIRST_ROWS)).map((item) => {
        const [tone, label] = STATES[item.state] ?? ["neutral", item.state];
        return <li className={styles.plan} key={item.id}>
          <div className={styles.clientIdentity}><strong>{item.assistant}</strong><small><Badge tone={tone}>{label}</Badge>
            {item.answered_at ? `Answered ${at(item.answered_at)}${item.answered_by ? ` in ${item.answered_by === "Telegram" ? "Telegram" : `the dashboard by ${item.answered_by}`}` : ""}` : `Asked ${at(item.asked_at)}`}</small></div>
          <details><summary>{item.question.split("\n").find((line) => line.trim()) ?? "Question"}</summary><p className={styles.question}>{item.question}</p></details>
          {item.reason ? <p>Reason: {item.reason}</p> : null}
          {outcomeText(item) ? <p className={styles.muted}>{outcomeText(item)}</p> : null}
        </li>;
      })}</ul>
      {past.length > FIRST_ROWS ? <Button variant="ghost" size="sm" aria-expanded={all} onClick={() => setAll((value) => !value)}>{all ? "Show fewer" : `Show all ${past.length}`}</Button> : null}
    </> : <EmptyState title="No decisions yet" description="Answers to assistant questions will appear here." />}
  </SettingsSection>;
}
