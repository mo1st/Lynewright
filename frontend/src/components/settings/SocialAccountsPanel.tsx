import { useEffect, useState, type FormEvent } from "react";
import {
  api, type SocialAccount, type SocialAppSettings, type SocialOAuthGroup,
  type SocialOAuthStatus, type SocialProvider, type SocialPublisherMode,
} from "../../api/client";
import { Badge, Button, FormField, Input, Select, Table } from "../ui";
import { SettingsSection } from "./SettingsSection";
import styles from "./Settings.module.css";

type AppInputs = Record<SocialOAuthGroup, { clientId: string; clientSecret: string }>;
type AppStates = Record<SocialOAuthGroup, SocialAppSettings | null>;
const GROUPS: Array<{ id: SocialOAuthGroup; label: string }> = [
  { id: "meta", label: "Meta (Facebook and Instagram)" },
  { id: "youtube", label: "Google (YouTube)" },
];

function dateTime(value: number | null): string {
  return value ? new Date(value * 1000).toLocaleString() : "—";
}

function errorNotice(reason: string | null): string {
  switch (reason) {
    case "provider_error": return "The provider cancelled or declined authorization. You can try again.";
    case "missing_code": return "The provider did not return an authorization code. Try again.";
    case "expired_state": return "This connect request expired. Start again from this page.";
    case "used_state": return "This connect request was already used. Start again from this page.";
    case "https_required": return "Set LYNEWRIGHT_PUBLIC_URL to HTTPS before connecting accounts.";
    case "app_unconfigured": return "Set the provider app credentials before connecting an account.";
    case "invalid_public_url": return "Check LYNEWRIGHT_PUBLIC_URL before connecting accounts.";
    case "no_accounts": return "Meta returned no Pages or Instagram accounts. In the Meta login screen, tick the Page (and its linked Instagram account), and make sure your profile has full control of that Page.";
    case "token_failed": return "The provider refused the authorization code. Check the app ID, secret, and redirect URI, then try again.";
    case "account_mismatch": return "The provider did not return the account you asked to reconnect. Choose it in the provider login screen and try again.";
    case "unknown_state": return "This connect request could not be verified. Start again from this page.";
    default: return "The account could not be connected. Check the provider setup and try again.";
  }
}

const OTHER_BRAND = "__other__";
function providerLabel(provider: SocialProvider): string {
  return provider === "youtube" ? "YouTube" : provider === "facebook" ? "Facebook Page" : "Instagram";
}

export function SocialAccountsPanel() {
  const [status, setStatus] = useState<SocialOAuthStatus | null>(null);
  const [apps, setApps] = useState<AppStates>({ meta: null, youtube: null });
  const [inputs, setInputs] = useState<AppInputs>({
    meta: { clientId: "", clientSecret: "" }, youtube: { clientId: "", clientSecret: "" },
  });
  const [accounts, setAccounts] = useState<SocialAccount[]>([]);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState("");
  const [saveErrors, setSaveErrors] = useState<Partial<Record<SocialOAuthGroup, string>>>({});
  const [saving, setSaving] = useState<Partial<Record<SocialOAuthGroup, boolean>>>({});
  const [provider, setProvider] = useState<SocialProvider>("youtube");
  // The brand is chosen on purpose before every connect, so an account never lands under the wrong one.
  const [brandChoice, setBrandChoice] = useState("");
  const [customBrand, setCustomBrand] = useState("");
  // Brands that already have an account. A new one is typed under "Other brand".
  const brands = [...new Set(accounts.map((item) => item.brand_id))].sort();
  const brandId = brandChoice === OTHER_BRAND ? customBrand.trim() : brandChoice;
  const [locale, setLocale] = useState("en");
  const [busyAccount, setBusyAccount] = useState("");
  const [notice, setNotice] = useState("");
  const [pending, setPending] = useState<Array<{ remote_account_id: string; name: string }> | null>(null);
  const [pendingId, setPendingId] = useState("");
  const [configId, setConfigId] = useState("");
  const [configError, setConfigError] = useState("");

  async function refresh() {
    setLoading(true);
    setLoadError("");
    try {
      const nextStatus = await api.getSocialOAuthStatus();
      if (!nextStatus.enabled) throw new Error("disabled");
      const [meta, youtube, accountResult] = await Promise.all([
        api.getSocialApp("meta"), api.getSocialApp("youtube"), api.listSocialAccounts(),
      ]);
      setStatus(nextStatus);
      setApps({ meta, youtube });
      setAccounts(accountResult.accounts);
    } catch {
      setLoadError("Social account settings could not be loaded. Try again.");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => { void refresh(); }, []);

  useEffect(() => {
    const query = new URLSearchParams(window.location.search);
    const result = query.get("result");
    if (!result) return;
    const id = query.get("pending") || "";
    if (result === "connected") setNotice("Social account connected.");
    else if (result === "error") setNotice(errorNotice(query.get("reason")));
    else if (result === "choose" && id) {
      setNotice("Choose the account to connect.");
      setPendingId(id);
      void api.getSocialPending(id).then((value) => setPending(value.candidates)).catch(() => setNotice("The account choices expired. Start again from this page."));
    }
    window.history.replaceState(null, "", window.location.pathname + window.location.hash);
  }, []);

  function setInput(group: SocialOAuthGroup, key: "clientId" | "clientSecret", value: string) {
    setInputs((current) => ({ ...current, [group]: { ...current[group], [key]: value } }));
  }

  async function saveApp(group: SocialOAuthGroup, event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = inputs[group];
    if (!value.clientId.trim() || !value.clientSecret.trim()) {
      setSaveErrors((current) => ({ ...current, [group]: "Enter both the client ID and client secret." }));
      return;
    }
    setSaving((current) => ({ ...current, [group]: true }));
    setSaveErrors((current) => ({ ...current, [group]: "" }));
    try {
      const saved = await api.saveSocialApp(group, { client_id: value.clientId.trim(), client_secret: value.clientSecret });
      setApps((current) => ({ ...current, [group]: saved }));
      setInputs((current) => ({ ...current, [group]: { clientId: "", clientSecret: "" } }));
      setNotice(`${GROUPS.find((item) => item.id === group)?.label} app credentials saved.`);
    } catch {
      setSaveErrors((current) => ({ ...current, [group]: "Could not save these app credentials. Check the values and retry." }));
    } finally {
      setSaving((current) => ({ ...current, [group]: false }));
    }
  }

  async function saveConfigId(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const value = configId.trim();
    if (value && !/^[0-9]{5,32}$/.test(value)) { setConfigError("The configuration ID is a number from the Meta console."); return; }
    setConfigError("");
    try {
      const saved = await api.saveSocialApp("meta", { config_id: value });
      setApps((current) => ({ ...current, meta: saved }));
      setConfigId("");
      setNotice(value ? "Meta configuration ID saved." : "Meta configuration ID removed.");
    } catch {
      setConfigError("Could not save the configuration ID. Save the Meta app credentials first, then retry.");
    }
  }

  function chooseBrand(value: string) {
    setBrandChoice(value);
    const known = accounts.find((item) => item.brand_id === value);
    if (known) setLocale(known.locale);
  }

  async function start(providerToConnect: SocialProvider, brand: string, language: string, remoteAccountId?: string) {
    const group: SocialOAuthGroup = providerToConnect === "youtube" ? "youtube" : "meta";
    if (!apps[group]?.configured) {
      setNotice("Configure this provider app before connecting an account.");
      return;
    }
    const key = `${brand}:${language}:${providerToConnect}`;
    setBusyAccount(key);
    setNotice("");
    try {
      const result = await api.startSocialOAuth(group, {
        provider: providerToConnect, brand_id: brand, locale: language,
        ...(remoteAccountId ? { remote_account_id: remoteAccountId } : {}),
      });
      window.location.assign(result.authorize_url);
    } catch {
      setNotice("Could not start provider authorization. Check the app settings and try again.");
      setBusyAccount("");
    }
  }

  async function selectAccount(remoteAccountId: string) {
    setBusyAccount(remoteAccountId);
    try {
      await api.selectSocialPending(pendingId, remoteAccountId);
      setPending(null);
      setPendingId("");
      setNotice("Social account connected.");
      await refresh();
    } catch {
      setNotice("That account could not be connected. Reload the choices and try again.");
    } finally {
      setBusyAccount("");
    }
  }

  async function disconnect(account: SocialAccount) {
    if (!window.confirm(`Disconnect ${account.provider} account ${account.remote_account_id}?`)) return;
    const key = `${account.brand_id}:${account.locale}:${account.provider}`;
    setBusyAccount(key);
    try {
      await api.disconnectSocialAccount(key);
      setNotice("Social account disconnected.");
      await refresh();
    } catch {
      setNotice("Could not disconnect this account. A publication may still be in progress; try again shortly.");
    } finally {
      setBusyAccount("");
    }
  }

  async function forget(account: SocialAccount) {
    const key = `${account.brand_id}:${account.locale}:${account.provider}`;
    if (!window.confirm(`Remove ${providerLabel(account.provider)} for ${account.brand_id} (${account.locale.toUpperCase()}) from the list? Publishing history is kept.`)) return;
    setBusyAccount(key);
    try {
      await api.forgetSocialAccount(key);
      setNotice("Social account removed.");
      await refresh();
    } catch {
      setNotice("Could not remove this account. A publication may still be in progress; try again shortly.");
    } finally {
      setBusyAccount("");
    }
  }

  async function changeMode(account: SocialAccount, mode: SocialPublisherMode) {
    const key = `${account.brand_id}:${account.locale}:${account.provider}`;
    const label = mode === "direct" ? "publish directly from Lynewright" : mode === "buffer" ? "publish through Buffer" : "not publish";
    if (!window.confirm(`Set ${account.provider} (${account.brand_id}, ${account.locale.toUpperCase()}) to ${label}?`)) return;
    setBusyAccount(key);
    try {
      await api.setSocialAccountMode(key, mode);
      setNotice(`${account.provider} now set to ${mode}.`);
      await refresh();
    } catch {
      setNotice("Could not change the publishing mode. A publication may be in progress, or the account is not connected.");
    } finally {
      setBusyAccount("");
    }
  }

  async function copyRedirect(uri: string) {
    if (!uri) { setNotice("The redirect URI is unavailable. Check LYNEWRIGHT_PUBLIC_URL."); return; }
    try {
      await navigator.clipboard.writeText(uri);
      setNotice("Redirect URI copied.");
    } catch {
      setNotice("Copy is unavailable. Select the redirect URI and copy it manually.");
    }
  }

  const columns = [
    { key: "brand", header: "Brand", render: (item: SocialAccount) => item.brand_id },
    { key: "locale", header: "Locale", render: (item: SocialAccount) => item.locale.toUpperCase() },
    { key: "provider", header: "Provider", render: (item: SocialAccount) => item.provider },
    { key: "remote", header: "Remote account ID", render: (item: SocialAccount) => item.remote_account_id },
    { key: "status", header: "Status", render: (item: SocialAccount) => <Badge tone={item.status === "connected" ? "success" : item.status === "needs_reconnect" ? "warning" : "neutral"}>{item.status.replaceAll("_", " ")}</Badge> },
    { key: "mode", header: "Publishing", render: (item: SocialAccount) => <Select aria-label={`Publishing mode for ${item.provider}`} value={item.publisher_mode ?? "buffer"} disabled={Boolean(busyAccount)} onChange={(event) => void changeMode(item, event.target.value as SocialPublisherMode)}>
      <option value="buffer">Buffer</option><option value="direct">Direct</option><option value="disabled">Disabled</option>
    </Select> },
    { key: "expiry", header: "Token expiry", render: (item: SocialAccount) => dateTime(item.token_expiry) },
    { key: "verified", header: "Last verified", render: (item: SocialAccount) => dateTime(item.last_verified_at) },
  ];

  if (loading) return <p role="status" className={styles.note}>Loading social accounts…</p>;
  if (loadError) return <SettingsSection title="Social accounts" description="Connect Facebook, Instagram, and YouTube accounts."><p role="alert" className={styles.error}>{loadError}</p><Button type="button" variant="secondary" onClick={() => void refresh()}>Try again</Button></SettingsSection>;
  if (!status) return null;

  return <div className={styles.stack}>
    <SettingsSection title="Social accounts" description="Connect provider accounts for direct publishing. App credentials are stored encrypted on this server.">
      {notice ? <p role="status" aria-live="polite" className={styles.note}>{notice}</p> : null}
      <div className={styles.grid}>
        {GROUPS.map(({ id, label }) => <section key={id} className={styles.surface} aria-labelledby={`social-app-${id}`}>
          <header><h2 id={`social-app-${id}`}>{label}</h2></header>
          <p>{apps[id]?.configured ? `Configured${apps[id]?.client_id_hint ? ` · client ID ending ${apps[id].client_id_hint}` : ""}` : "Not configured"}</p>
          <form className={styles.form} onSubmit={(event) => void saveApp(id, event)}>
            <FormField label="Client ID" htmlFor={`social-${id}-client-id`} required>
              <Input id={`social-${id}-client-id`} name={`social-${id}-client-id`} autoComplete="off" value={inputs[id].clientId} onChange={(event) => setInput(id, "clientId", event.target.value)} required />
            </FormField>
            <FormField label="Client secret" htmlFor={`social-${id}-client-secret`} helpText="The secret is never returned after saving." required>
              <Input id={`social-${id}-client-secret`} name={`social-${id}-client-secret`} type="password" autoComplete="new-password" value={inputs[id].clientSecret} onChange={(event) => setInput(id, "clientSecret", event.target.value)} required />
            </FormField>
            {saveErrors[id] ? <p role="alert" className={styles.error}>{saveErrors[id]}</p> : null}
            <Button type="submit" busy={Boolean(saving[id])}>{apps[id]?.configured ? "Replace credentials" : "Save credentials"}</Button>
          </form>
          {id === "meta" && apps.meta?.configured ? <form className={styles.form} onSubmit={(event) => void saveConfigId(event)}>
            <p>{apps.meta?.config_id ? `Login for Business configuration: ${apps.meta.config_id}` : "No Login for Business configuration ID (permissions are requested directly)."}</p>
            <FormField label="Configuration ID" htmlFor="social-meta-config-id" helpText="From Facebook Login for Business → Configurations. Leave empty and save to remove it.">
              <Input id="social-meta-config-id" name="social-meta-config-id" inputMode="numeric" autoComplete="off" value={configId} onChange={(event) => setConfigId(event.target.value)} />
            </FormField>
            {configError ? <p role="alert" className={styles.error}>{configError}</p> : null}
            <Button type="submit" variant="secondary">Save configuration ID</Button>
          </form> : null}
        </section>)}
      </div>
    </SettingsSection>

    <SettingsSection title="Connect an account" description="Choose which brand this account publishes for, then its language and provider. Each brand publishes only to its own accounts.">
      <form className={styles.form} onSubmit={(event) => {
        event.preventDefault();
        if (!window.confirm(`Connect ${providerLabel(provider)} for ${brandId} (${locale.toUpperCase()})?`)) return;
        void start(provider, brandId, locale);
      }}>
        <div className={styles.grid}>
          <FormField label="Brand" htmlFor="social-brand" required>
            <Select id="social-brand" name="brand" value={brandChoice} onChange={(event) => chooseBrand(event.target.value)} required>
              <option value="" disabled>Choose a brand</option>
              {brands.map((id) => <option key={id} value={id}>{id}</option>)}
              <option value={OTHER_BRAND}>Other brand…</option>
            </Select>
          </FormField>
          {brandChoice === OTHER_BRAND ? <FormField label="New brand ID" htmlFor="social-brand-custom" required>
            <Input id="social-brand-custom" name="brand_id" value={customBrand} onChange={(event) => setCustomBrand(event.target.value)} required pattern="[a-z][a-z0-9_-]{1,31}" placeholder="e.g. my-brand" />
          </FormField> : null}
          <FormField label="Language code" htmlFor="social-locale" required>
            <Input id="social-locale" name="locale" value={locale} onChange={(event) => setLocale(event.target.value.trim())} required pattern="[a-z]{2,3}(-[A-Za-z0-9]{2,8}){0,3}" placeholder="e.g. en" />
          </FormField>
          <FormField label="Provider" htmlFor="social-provider" required>
            <Select id="social-provider" name="provider" value={provider} onChange={(event) => setProvider(event.target.value as SocialProvider)}>
              <option value="youtube">YouTube</option><option value="facebook">Facebook Page</option><option value="instagram">Instagram business account</option>
            </Select>
          </FormField>
        </div>
        <div className={styles.actions}>
          <Button type="submit" disabled={!brandId || !apps[provider === "youtube" ? "youtube" : "meta"]?.configured} busy={Boolean(busyAccount)}>Connect</Button>
        </div>
      </form>
    </SettingsSection>

    <SettingsSection title="Connected accounts" description="Review the account status and token freshness. Disconnecting removes its stored token; a disconnected account can then be removed from the list.">
      <Table columns={columns} rows={accounts} getRowKey={(item) => `${item.brand_id}:${item.locale}:${item.provider}`} label="Social accounts" empty="No social accounts are connected yet." rowActions={(item) => <div className={styles.actions}>
        <Button type="button" variant="secondary" disabled={!apps[item.provider === "youtube" ? "youtube" : "meta"]?.configured} busy={busyAccount === `${item.brand_id}:${item.locale}:${item.provider}`} onClick={() => void start(item.provider, item.brand_id, item.locale, item.remote_account_id)}>Reconnect</Button>
        {item.status === "disconnected"
          ? <Button type="button" variant="danger" disabled={Boolean(busyAccount)} onClick={() => void forget(item)}>Remove</Button>
          : <Button type="button" variant="danger" disabled={Boolean(busyAccount)} onClick={() => void disconnect(item)}>Disconnect</Button>}
      </div>} />
    </SettingsSection>

    {pending ? <SettingsSection title="Choose an account" description="The provider returned more than one account. Select the one to connect.">
      <div className={styles.stack}>
        {pending.map((item) => <div key={item.remote_account_id} className={styles.footer}>
          <div><strong>{item.name}</strong><br /><small>{item.remote_account_id}</small></div>
          <Button type="button" busy={busyAccount === item.remote_account_id} disabled={Boolean(busyAccount)} onClick={() => void selectAccount(item.remote_account_id)}>Connect this account</Button>
        </div>)}
      </div>
    </SettingsSection> : null}

    <SettingsSection title="Provider redirect URIs" description="Add these exact URLs to the provider app before connecting accounts.">
      <div className={styles.stack}>
        {GROUPS.map(({ id, label }) => <div key={id} className={styles.footer}>
          <div className={styles.identity}><strong>{label}</strong><code>{status.redirect_uris[id] || "Unavailable: check LYNEWRIGHT_PUBLIC_URL"}</code></div>
          <Button type="button" variant="secondary" disabled={!status.redirect_uris[id]} onClick={() => void copyRedirect(status.redirect_uris[id])}>Copy URI</Button>
        </div>)}
        <p className={styles.help}>Meta: turn on Facebook Login → Client OAuth Login, Web OAuth Login, Enforce HTTPS, and Use Strict Mode; add its URI under Valid OAuth Redirect URIs. Google: add the YouTube URI under Authorized redirect URIs.</p>
      </div>
    </SettingsSection>
  </div>;
}
