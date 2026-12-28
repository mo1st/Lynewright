import { useEffect, useState } from "react";
import { apiRequest } from "../../api/client";
import { confirmAction } from "../../context/ConfirmContext";
import { Banner, Button, FormField, Input, Select } from "../ui";
import styles from "./Settings.module.css";

type KeyedProvider = { id: string; kind: "builtin" | "openai_compatible"; base_url: string; models: string[] };
type KeysResponse = { providers: KeyedProvider[] };
const base = "/api/ai/providers/opencode/keys";

/** OpenCode's built-in providers; "custom" adds any OpenAI-compatible endpoint. */
const BUILTIN: Array<{ id: string; label: string }> = [
  { id: "opencode", label: "OpenCode Zen" },
  { id: "openrouter", label: "OpenRouter" },
  { id: "deepseek", label: "DeepSeek" },
  { id: "anthropic", label: "Anthropic" },
  { id: "openai", label: "OpenAI" },
  { id: "google", label: "Google (Gemini API key)" },
  { id: "groq", label: "Groq" },
  { id: "mistral", label: "Mistral" },
  { id: "xai", label: "xAI (Grok)" },
];

const message = (reason: unknown, fallback: string) => (reason instanceof Error ? reason.message : fallback);

export function OpenCodeKeysPanel() {
  const [providers, setProviders] = useState<KeyedProvider[] | null>(null);
  const [choice, setChoice] = useState("opencode");
  const [customId, setCustomId] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [baseUrl, setBaseUrl] = useState("");
  const [models, setModels] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let active = true;
    apiRequest<KeysResponse>(base)
      .then((value) => { if (active) setProviders(value.providers); })
      .catch((reason) => { if (active) setError(message(reason, "Could not read OpenCode keys.")); });
    return () => { active = false; };
  }, []);

  const custom = choice === "custom";
  const providerId = custom ? customId.trim().toLowerCase() : choice;

  async function save() {
    setBusy(true); setError("");
    try {
      const body = custom
        ? { provider: providerId, api_key: apiKey.trim(), base_url: baseUrl.trim(), models: models.split(/[\s,]+/).filter(Boolean) }
        : { provider: providerId, api_key: apiKey.trim() };
      const value = await apiRequest<KeysResponse>(base, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
      setProviders(value.providers); setApiKey("");
    } catch (reason) { setError(message(reason, "Could not save the key.")); }
    finally { setBusy(false); }
  }

  async function remove(id: string) {
    if (!(await confirmAction({
      title: `Remove the ${id} key?`,
      message: "OpenCode steps using this provider stop working until a key is added again.",
      confirmLabel: "Remove key", tone: "danger",
    }))) return;
    setBusy(true); setError("");
    try { setProviders((await apiRequest<KeysResponse>(`${base}/${encodeURIComponent(id)}`, { method: "DELETE" })).providers); }
    catch (reason) { setError(message(reason, "Could not remove the key.")); }
    finally { setBusy(false); }
  }

  const ready = Boolean(apiKey.trim()) && (!custom || (/^[a-z0-9][a-z0-9-]{1,39}$/.test(providerId) && baseUrl.trim().startsWith("https://") && Boolean(models.trim())));
  return <div className={`${styles.wide} ${styles.stack}`}>
    {error ? <Banner tone="warning" title="OpenCode keys need attention">{error}</Banner> : null}
    <p className={styles.note}>
      OpenCode runs on this server with your own provider keys. Keys are kept only in the protected runner and are never shown again.
      Choose the model as <code>provider/model</code>, for example <code>openrouter/deepseek/deepseek-chat</code>.
    </p>
    {providers?.length ? <ul className={styles.stack}>
      {providers.map((row) => <li key={row.id} className={styles.inline}>
        <span><strong>{row.id}</strong>{row.kind === "openai_compatible" ? ` · ${row.base_url} · ${row.models.join(", ")}` : ""} · key saved</span>
        <Button variant="secondary" busy={busy} onClick={() => void remove(row.id)}>Remove</Button>
      </li>)}
    </ul> : providers ? <p className={styles.note}>No OpenCode keys yet. Add one below, then load models.</p> : null}
    <FormField label="Add a provider key" htmlFor="oc-provider" className={styles.wide}>
      <Select id="oc-provider" value={choice} onChange={(event) => setChoice(event.target.value)}>
        {BUILTIN.map((row) => <option key={row.id} value={row.id}>{row.label}</option>)}
        <option value="custom">Other OpenAI-compatible endpoint…</option>
      </Select>
    </FormField>
    {custom ? <>
      <FormField label="Provider name" htmlFor="oc-custom-id" helpText="Lowercase letters, digits and dashes; used in the model id, e.g. myhost/model-name.">
        <Input id="oc-custom-id" value={customId} spellCheck={false} onChange={(event) => setCustomId(event.target.value)} />
      </FormField>
      <FormField label="Base URL" htmlFor="oc-base-url" helpText="Must start with https://, e.g. https://api.example.com/v1">
        <Input id="oc-base-url" type="url" value={baseUrl} onChange={(event) => setBaseUrl(event.target.value)} />
      </FormField>
      <FormField label="Model ids" htmlFor="oc-models" helpText="One or more, separated by spaces or commas.">
        <Input id="oc-models" value={models} spellCheck={false} onChange={(event) => setModels(event.target.value)} />
      </FormField>
    </> : null}
    <FormField label="API key" htmlFor="oc-api-key">
      <Input id="oc-api-key" type="password" autoComplete="off" value={apiKey} onChange={(event) => setApiKey(event.target.value)} />
    </FormField>
    <div className={styles.actions}><Button variant="secondary" busy={busy} disabled={!ready} onClick={() => void save()}>Save key</Button></div>
  </div>;
}
