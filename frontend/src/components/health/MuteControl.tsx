import { MUTE_CHOICES } from "../../api/healthClient";
import { Button, Cluster } from "../ui";
import styles from "./Health.module.css";

export function MuteControl({ name, busy, onMute }: { name: string; busy: boolean; onMute: (hours: number | null) => void }) {
  return <details className={styles.mute}>
    <summary aria-label={`Mute ${name}`}>Mute</summary>
    <Cluster>{MUTE_CHOICES.map((choice) => <Button key={choice.label} variant="secondary" size="sm" disabled={busy} onClick={() => onMute(choice.hours)}>{choice.label}</Button>)}</Cluster>
    <p className={styles.facts}>No messages about it while it is muted.</p>
  </details>;
}
