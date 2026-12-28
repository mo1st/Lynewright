import { useCallback, useEffect, useState } from "react";
import { api, ApiError, describeApiError, type IntegrationDeployment } from "../../api/client";
import { confirmAction } from "../../context/ConfirmContext";
import { Badge, Button, EmptyState, useToast } from "../ui";
import { SettingsSection } from "./SettingsSection";
import styles from "./AssistantsPanel.module.css";

const labels: Record<string, string> = { awaiting_approval: "Needs approval", queued: "Waiting for worker", deploying: "Deploying", awaiting_readiness: "Checking connection", ready: "Runtime connected", needs_attention: "Needs attention" };

export function DeploymentApprovalsPanel({ projectId }: { projectId: string }) {
  const [items, setItems] = useState<IntegrationDeployment[]>([]);
  const [enabled, setEnabled] = useState(false);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState("");
  const [error, setError] = useState("");
  const { addToast } = useToast();
  const reload = useCallback(async () => {
    if (!projectId) return;
    setLoading(true); setError("");
    try {
      const result = await api.listIntegrationDeployments(projectId);
      setEnabled(result.enabled); setItems(result.requests);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status === 404) setEnabled(false);
      else setError(describeApiError(caught, "Deployment requests could not be loaded."));
    } finally { setLoading(false); }
  }, [projectId]);
  useEffect(() => { void reload(); }, [reload]);
  async function approve(item: IntegrationDeployment) {
    if (!await confirmAction({ title: `Deploy ${item.integration_name}?`, message: "This authorizes the reviewed package to build and start on its assigned worker. The integration remains disabled until its permissions are reviewed and it is enabled in Integrations.", confirmLabel: "Approve deployment" })) return;
    setBusy(item.id); setError("");
    try {
      await api.approveIntegrationDeployment(item.id, item.intent_hash);
      addToast({ tone: "success", message: "Deployment approved. The worker will report its progress here." });
      await reload();
    } catch (caught) { setError(describeApiError(caught, "Deployment could not be approved. Refresh and review the current request.")); }
    finally { setBusy(""); }
  }
  if (!enabled && !error) return null;
  return <SettingsSection title="Software deployment" description="Review software before it starts on a deployment worker. Approval is limited to these exact inputs." actions={<Button type="button" variant="secondary" busy={loading} onClick={() => void reload()}>Refresh deployments</Button>}>
    {error ? <p role="alert" className={styles.error}>{error}</p> : null}
    {items.length ? <div className={styles.form}>{items.map(item => {
      const expired = item.expires_at <= Date.now() / 1000;
      return <article className={styles.plan} key={item.id}>
        <h3>{item.integration_name}</h3>
        <Badge tone={item.runtime_ready ? "success" : item.state === "needs_attention" ? "warning" : "neutral"}>{item.state === "awaiting_approval" && expired ? "Preview expired" : labels[item.state] || item.state}</Badge>
        <p>{item.intent.memory_bytes / 1048576} MB memory · {item.intent.cpu_millis / 1000} CPU · {item.intent.pids} processes</p>
        <p>No direct network access. A scoped connection lets the runtime communicate with Lynewright.</p>
        <details><summary>Review package and verification details</summary><dl>
          <dt>Assigned worker</dt><dd><code>{item.worker_id}</code></dd>
          <dt>Pinned image</dt><dd><code>{item.intent.image}</code></dd>
          {item.intent.wheel_sha256 ? <><dt>Package hash</dt><dd><code>{item.intent.wheel_sha256}</code></dd></> : null}
          <dt>Approval hash</dt><dd><code>{item.intent_hash}</code></dd>
        </dl></details>
        {item.state === "awaiting_approval" ? expired ? <p role="status">Ask the assistant to prepare a fresh preview before approval.</p> : <Button type="button" variant="primary" disabled={!!busy} busy={busy === item.id} onClick={() => void approve(item)}>Approve deployment</Button>
          : item.state === "needs_attention" ? <p role="status">Deployment stopped. An administrator needs to inspect the assigned worker before retrying.</p>
            : item.state === "ready" ? <p role="status">{item.runtime_ready ? "The runtime loaded its declared contracts. Review permissions and verify its operations in Integrations before enabling it." : "The last runtime observation is stale. Refresh to check its connection."}</p>
              : <p role="status">{labels[item.state] || item.state}. Refresh to check progress.</p>}
      </article>;
    })}</div> : loading ? <p role="status">Loading deployment requests…</p> : <EmptyState title="No deployment requests" description="Deployment previews prepared by an assistant appear here for approval." />}
  </SettingsSection>;
}
