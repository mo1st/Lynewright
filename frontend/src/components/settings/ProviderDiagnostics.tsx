import { SETTINGS_ADVANCED_DRAWERS } from "../../navigation";
import type { AiProviderTestResponse, AiSettingsRead } from "../../types";
import { Badge } from "../ui";
import styles from "./Settings.module.css";

type Props = {
  savedSettings: AiSettingsRead | null;
  testResult: AiProviderTestResponse | null;
  profileTestResult: AiProviderTestResponse | null;
  openDrawers: Record<string, boolean>;
  onToggleDrawer: (id: string, open: boolean) => void;
};

export function ProviderDiagnostics({ savedSettings, testResult, profileTestResult, openDrawers, onToggleDrawer }: Props) {
  const result = profileTestResult ?? testResult;
  const drawer = SETTINGS_ADVANCED_DRAWERS[0].id;
  return <details className={styles.advanced} id={drawer} open={Boolean(openDrawers[drawer])} onToggle={(event) => onToggleDrawer(drawer, event.currentTarget.open)}>
    <summary>Provider status &amp; diagnostics<small>Active configuration and the most recent connection check</small></summary>
    <div className={styles.advancedBody}>
      <div className={styles.grid}>
        <section className={styles.form} aria-label="Active configuration">
          <strong>Active configuration</strong>
          {savedSettings ? <dl className={styles.diagnostics}>
            <dt>Provider</dt><dd>{savedSettings.provider}</dd>
            <dt>Model</dt><dd>{savedSettings.model}</dd>
            <dt>Saved key</dt><dd>{savedSettings.api_key_set ? "Available" : "Not configured"}</dd>
            <dt>Storage</dt><dd>{savedSettings.storage_warning || "No storage warning"}</dd>
          </dl> : <p className={styles.help}>Configuration has not loaded.</p>}
        </section>
        <section className={styles.form} aria-label="Provider test">
          <strong>Latest connection check</strong>
          {result ? <dl className={styles.diagnostics}>
            <dt>Result</dt><dd><Badge tone={result.ok ? "success" : "danger"}>{result.ok ? "Passed" : "Failed"}</Badge></dd>
            <dt>Fallback</dt><dd>{result.fallback_available ? "Available" : "Unavailable"}</dd>
            {result.error ? <><dt>Error</dt><dd>{result.error}</dd></> : null}
            {result.hint ? <><dt>Next step</dt><dd>{result.hint}</dd></> : null}
            {([['failure_kind', 'Failure kind'], ['http_status', 'HTTP status'], ['endpoint', 'Endpoint'], ['provider_response', 'Provider response']] as const).map(([key, label]) => result.details?.[key] ? <div className={styles.diagnosticRow} key={key}><dt>{label}</dt><dd>{String(result.details[key])}</dd></div> : null)}
          </dl> : <p className={styles.help}>Choose Test on a provider to check its connection. Results appear here.</p>}
        </section>
      </div>
    </div>
  </details>;
}
