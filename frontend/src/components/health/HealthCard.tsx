import { CheckCircle2 } from "lucide-react";
import { epoch, type HealthItem, type HealthState } from "../../api/healthClient";
import { useAttention } from "../../context/AttentionContext";
import { useHealth } from "../../context/HealthContext";
import { absoluteTime, relativeTime } from "../../lib/time";
import { navigate } from "../../router";
import { settingsPath } from "../../navigation";
import { Badge, Banner, Button, Card, Section } from "../ui";
import { MuteControl } from "./MuteControl";
import { useMuting } from "./useMuting";
import styles from "./Health.module.css";

function Since({ value }: { value: string | null }) {
  const seconds = epoch(value);
  return seconds === null ? null : <p className={styles.facts}><span>Since <time title={absoluteTime(seconds)}>{relativeTime(seconds)}</time></span></p>;
}

export function Problem({ item }: { item: HealthItem }) {
  return <>
    <div className={styles.heading}><strong>{item.name}</strong><Badge tone={item.status === "bad" ? "danger" : "warning"}>{item.status === "bad" ? "Not working" : "Warning"}</Badge></div>
    <p className={styles.text}>{item.summary}</p>
    {item.meaning ? <p className={styles.text}>{item.meaning}</p> : null}
    {item.action ? <p className={styles.text}><strong>What to do:</strong> {item.action}</p> : null}
    <Since value={item.since} />
  </>;
}

/** Why the watch cannot be trusted right now, in words without a raw time stamp. */
export function notWatching(data: HealthState): string {
  const checked = epoch(data.checked_at);
  if (/switched off/i.test(data.summary)) return "The health watch is switched off, so nothing is being checked.";
  if (checked === null) return "The health watch has not looked yet.";
  return `The health watch has not looked since ${relativeTime(checked)}, so this may be out of date.`;
}

export function HealthCard({ isAdmin = false }: { isAdmin?: boolean }) {
  const { data, error, refresh } = useHealth();
  const attention = useAttention();
  const { busy, mute, unmute } = useMuting(refresh);
  const retry = <Button variant="secondary" size="sm" onClick={() => void refresh()}>Try again</Button>;
  const details = isAdmin ? <a className={styles.link} href={settingsPath("health")} onClick={(event) => { if (event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) { event.preventDefault(); navigate(settingsPath("health")); } }}>All checks</a> : null;

  if (!data) return error
    ? <Banner tone="danger" title="Could not check whether everything works">{error} {retry}</Banner>
    : <p role="status">Checking that everything works…</p>;

  const checked = epoch(data.checked_at);
  const checkedText = checked === null ? "" : `Checked ${relativeTime(checked)}.`;
  const unknown = data.checks.filter((check) => check.alerts && !check.muted && check.status === "unknown").length;
  const problems = data.needs_you;
  const muted = data.muted;
  const failing = Boolean(attention.data?.totals.failed);
  const fine = !error && data.watching && !problems.length;
  const line = !fine ? "" : unknown ? `No problem found, but ${unknown} ${unknown === 1 ? "thing" : "things"} could not be checked yet.`
    : muted.length ? "Nothing new is wrong." : failing ? "Lynewright itself is working." : "Everything works.";

  return <Section title={fine ? undefined : "Lynewright health"} className={styles.section}>
    {error ? <Banner tone="danger" title="Could not check just now">What is below is the last answer. {checkedText} {error} {retry}</Banner> : null}
    {!data.watching ? <Banner tone="warning" title="Nothing is being watched">{notWatching(data)} {details}</Banner> : null}
    {fine ? <p className={styles.fine} role="status">{unknown ? null : <CheckCircle2 size={18} aria-hidden="true" className={styles.fineIcon} />}<span>{line} {checkedText}</span>{unknown ? details : null}</p> : null}
    {problems.length ? <ul className={styles.list} aria-label="Health problems">{problems.map((item) => <li key={`${item.check_id}:${item.target}`}>
      <Card padded className={styles.item}>
        <Problem item={item} />
        {isAdmin ? <MuteControl name={item.name} busy={busy === `${item.check_id}:${item.target}`} onMute={(hours) => void mute(item.check_id, item.target, hours)} /> : null}
      </Card>
    </li>)}</ul> : null}
    {muted.length ? <details className={styles.mute}>
      <summary>{muted.length} muted {muted.length === 1 ? "problem" : "problems"}</summary>
      <ul className={styles.list} aria-label="Muted problems">{muted.map((item) => <li key={`${item.check_id}:${item.target}`} className={styles.mutedRow}>
        <span className={styles.text}><strong>{item.name}:</strong> {item.summary}</span>
        {isAdmin ? <Button variant="secondary" size="sm" aria-label={`Unmute ${item.name}`} disabled={busy === `${item.check_id}:${item.target}`} onClick={() => void unmute(item.check_id, item.target)}>Unmute</Button> : null}
      </li>)}</ul>
    </details> : null}
    {!fine && data.watching && checkedText && !error ? <p className={styles.facts}><span>{checkedText}</span>{details}</p> : null}
  </Section>;
}
