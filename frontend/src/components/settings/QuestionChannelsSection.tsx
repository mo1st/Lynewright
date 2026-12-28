import { useCallback, useEffect, useState, type MouseEvent } from "react";
import { assistantsApi, type ApprovalPreferences, type Channel } from "../../api/assistantsClient";
import { describeApiError } from "../../api/client";
import { confirmAction } from "../../context/ConfirmContext";
import { navigate } from "../../router";
import { Badge, Button, FormField, Select, useToast } from "../ui";
import { SettingsSection } from "./SettingsSection";
import styles from "./AssistantsPanel.module.css";

type Scope = "workspace" | "project" | "client";
type Row = { scope: Scope; id: string; name: string; channel: Channel | null; ready?: boolean };

const needsChat = (channel: Channel) => channel === "telegram" || channel === "telegram_enforced";

/** A project or an assistant without its own choice follows the wider one, which "Automatic" means there. */
const INHERITS: Record<Exclude<Scope, "workspace">, string> = {
  project: "Follows the choice for the whole workspace.",
  client: "Follows the project's choice, or else the workspace's.",
};

function goToLimits(event: MouseEvent<HTMLAnchorElement>) {
  if (event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault(); navigate("/settings/limits");
}

export function QuestionChannelsSection() {
  const [data, setData] = useState<ApprovalPreferences | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState("");
  const { addToast } = useToast();
  const load = useCallback(async () => {
    setError("");
    try { setData(await assistantsApi.preferences()); }
    catch (caught) { setError(describeApiError(caught, "These settings could not be loaded.")); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  async function choose(row: Row, value: string) {
    if (!data) return;
    const channel = (value === "auto" && row.scope !== "workspace" ? null : value) as Channel | null;
    const unlinked = data.projects.filter((project) => !project.telegram_ready).map((project) => project.name);
    const deadEnd = row.scope !== "project" && channel !== null && needsChat(channel) && unlinked.length > 0;
    const loosens = row.channel === "telegram_enforced" && channel !== "telegram_enforced";
    if (deadEnd && !(await confirmAction({
      title: "Some projects have no Telegram chat",
      message: `Questions for ${unlinked.join(", ")} could not be delivered until a chat is linked in Settings > Telegram.`,
      confirmLabel: "Use it anyway",
    }))) return;
    if (loosens && !(await confirmAction({
      title: "Allow other ways to answer?",
      message: "A tap in Telegram will no longer be the only thing that counts. An answer given in the assistant's app can count too.",
      confirmLabel: "Allow other ways",
    }))) return;
    setBusy(`${row.scope}:${row.id}`); setError("");
    try {
      setData(await assistantsApi.savePreference(row.scope, row.id, channel));
      addToast({ tone: "success", message: `Saved for ${row.name}.` });
    } catch (caught) { setError(describeApiError(caught, "That choice could not be saved.")); }
    finally { setBusy(""); }
  }

  function field(row: Row) {
    if (!data) return null;
    const own = row.channel && !(row.scope !== "workspace" && row.channel === "auto") ? row.channel : "auto";
    const noChat = row.scope === "project" ? row.ready === false : data.projects.length > 0 && data.projects.every((project) => !project.telegram_ready);
    const description = own === "auto" && row.scope !== "workspace" ? INHERITS[row.scope] : data.choices.find((item) => item.value === own)?.description;
    const id = `ask-${row.scope}-${row.id || "all"}`;
    return <div className={styles.choice} key={id}>
      <FormField label={row.name} htmlFor={id} helpText={description}>
        <Select id={id} value={own} disabled={Boolean(busy)} onChange={(event) => void choose(row, event.target.value)}>
          {data.choices.map((item) => <option key={item.value} value={item.value} disabled={noChat && needsChat(item.value) && item.value !== own}>{item.label}</option>)}
        </Select>
      </FormField>
      {row.scope === "project" && row.ready === false ? <p className={needsChat(own) ? styles.warning : styles.muted}>
        <Badge tone="warning">No Telegram chat linked</Badge> {needsChat(own) ? "Questions cannot be delivered. Link a chat in Settings > Telegram, or choose another way." : "Link one in Settings > Telegram to ask there."}
      </p> : null}
    </div>;
  }

  const minutes = (key: string) => data?.times[key];
  return <SettingsSection title="Where should questions be asked?" description="Assistants ask before they do something that needs your OK. Choose where the question reaches you.">
    {error ? <p role="alert" className={styles.error}>{error}</p> : null}
    {!data ? error ? <Button variant="secondary" onClick={() => void load()}>Try again</Button> : <p role="status">Loading…</p> : <div className={styles.form}>
      {field({ scope: "workspace", id: "", name: "Whole workspace", channel: data.workspace.channel })}
      {data.workspace.channel === "telegram_enforced" ? <p className={styles.muted}>The workspace is set to Only in Telegram, so it wins over every choice below.</p> : null}
      {data.projects.length ? <fieldset className={styles.scopeList}><legend>Projects</legend>
        {data.projects.map((project) => field({ scope: "project", id: project.id, name: project.name, channel: project.channel, ready: project.telegram_ready }))}
      </fieldset> : null}
      {data.clients.length ? <fieldset className={styles.scopeList}><legend>Connected assistants</legend>
        {data.clients.map((client) => field({ scope: "client", id: client.id, name: client.name, channel: client.channel }))}
      </fieldset> : null}
      <p className={styles.muted}>You have {minutes("approval_open_minutes")} minutes to answer, and an approval can be used for {minutes("approval_use_minutes")} minutes. <a href="/settings/limits" onClick={goToLimits}>Change these times in Limits</a>.</p>
    </div>}
  </SettingsSection>;
}
