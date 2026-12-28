/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api, type SocialOAuthStatus } from "../../api/client";
import { SocialAccountsPanel } from "./SocialAccountsPanel";

const status: SocialOAuthStatus = {
  enabled: true,
  redirect_uris: {
    meta: "https://app.example.com/api/social/oauth/meta/callback",
    youtube: "https://app.example.com/api/social/oauth/youtube/callback",
  },
};
let host: HTMLDivElement | null = null;
let root: Root | undefined;

async function renderPanel(search = "") {
  window.history.replaceState({}, "", `/settings/social${search}`);
  host = document.createElement("div");
  document.body.appendChild(host);
  root = createRoot(host);
  await act(async () => {
    root?.render(<SocialAccountsPanel />);
    await new Promise((resolve) => window.setTimeout(resolve, 0));
  });
}

beforeEach(() => {
  vi.spyOn(api, "getSocialOAuthStatus").mockResolvedValue(status);
  vi.spyOn(api, "getSocialApp").mockResolvedValue({ configured: false, client_id_hint: null, updated_at: null });
  vi.spyOn(api, "listSocialAccounts").mockResolvedValue({ accounts: [] });
  vi.spyOn(api, "getSocialPending").mockResolvedValue({ candidates: [] });
});

afterEach(async () => {
  if (root) await act(async () => { root?.unmount(); });
  host?.remove();
  host = null;
  root = undefined;
  vi.restoreAllMocks();
});

describe("SocialAccountsPanel", () => {
  it("shows app forms when credentials are not configured", async () => {
    await renderPanel();
    expect(host!.textContent).toContain("Not configured");
    expect(host!.textContent).toContain("Save credentials");
    expect(host!.querySelectorAll('input[type="password"]')).toHaveLength(2);
    expect([...host!.querySelectorAll<HTMLInputElement>('input[type="password"]')].every((input) => input.value === "")).toBe(true);
  });

  it("shows connected accounts and their status", async () => {
    vi.mocked(api.listSocialAccounts).mockResolvedValue({ accounts: [{
      brand_id: "main", locale: "es", provider: "youtube", remote_account_id: "channel-7",
      status: "connected", token_expiry: 1_800_000_000, last_verified_at: 1_799_000_000,
    }] });
    await renderPanel();
    expect(host!.textContent).toContain("channel-7");
    expect(host!.textContent).toContain("connected");
    expect(host!.textContent).toContain("Reconnect");
    expect(host!.textContent).toContain("Disconnect");
  });

  it("removes a disconnected account from the list after confirmation", async () => {
    vi.mocked(api.listSocialAccounts).mockResolvedValue({ accounts: [{
      brand_id: "main", locale: "en", provider: "facebook", remote_account_id: "page-9",
      status: "disconnected", token_expiry: null, last_verified_at: 1,
    }] });
    const forget = vi.spyOn(api, "forgetSocialAccount").mockResolvedValue({ account_key: "main:en:facebook", status: "removed" });
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    await renderPanel();
    expect([...host!.querySelectorAll("button")].some((b) => b.textContent === "Disconnect")).toBe(false);
    const remove = [...host!.querySelectorAll("button")].find((b) => b.textContent === "Remove")!;
    await act(async () => { remove.click(); await new Promise((r) => window.setTimeout(r, 0)); });
    expect(confirm.mock.calls[0][0]).toContain("Facebook");
    expect(forget).toHaveBeenCalledWith("main:en:facebook");
    expect(host!.textContent).toContain("Social account removed.");
  });

  it("loads the chooser for a multi-account callback", async () => {
    const getPending = vi.spyOn(api, "getSocialPending").mockResolvedValue({ candidates: [
      { remote_account_id: "page-1", name: "North Page" },
      { remote_account_id: "page-2", name: "South Page" },
    ] });
    await renderPanel("?result=choose&pending=pending-id");
    expect(getPending).toHaveBeenCalledWith("pending-id");
    expect(host!.textContent).toContain("Choose an account");
    expect(host!.textContent).toContain("North Page");
    expect(host!.textContent).toContain("South Page");
  });

  it("explains a Meta login that returned no Pages", async () => {
    await renderPanel("?result=error&reason=no_accounts");
    expect(host!.textContent).toContain("Meta returned no Pages or Instagram accounts");
  });

  it("shows the Meta configuration ID field once the app is configured", async () => {
    vi.mocked(api.getSocialApp).mockImplementation(async (group) => group === "meta"
      ? { configured: true, client_id_hint: "5605", updated_at: 1, config_id: "1234567890123" }
      : { configured: false, client_id_hint: null, updated_at: null });
    await renderPanel();
    expect(host!.querySelector("#social-meta-config-id")).not.toBeNull();
    expect(host!.textContent).toContain("Login for Business configuration: 1234567890123");
  });

  it("shows the publishing mode selector per account", async () => {
    vi.mocked(api.listSocialAccounts).mockResolvedValue({ accounts: [{
      brand_id: "main", locale: "es", provider: "facebook", remote_account_id: "page-1",
      status: "connected", token_expiry: null, last_verified_at: 1, publisher_mode: "direct",
    }] });
    await renderPanel();
    const select = host!.querySelector<HTMLSelectElement>('select[aria-label="Publishing mode for facebook"]');
    expect(select).not.toBeNull();
    expect(select!.value).toBe("direct");
  });

  it("requires choosing a brand before connecting (no default)", async () => {
    vi.mocked(api.getSocialApp).mockResolvedValue({ configured: true, client_id_hint: "x", updated_at: 1 });
    vi.mocked(api.listSocialAccounts).mockResolvedValue({ accounts: [
      { brand_id: "brand-b", locale: "en", provider: "youtube", remote_account_id: "channel-2", status: "connected", token_expiry: null, last_verified_at: 1, publisher_mode: "direct" },
      { brand_id: "main", locale: "es", provider: "youtube", remote_account_id: "channel-1", status: "connected", token_expiry: null, last_verified_at: 1, publisher_mode: "direct" },
    ] });
    await renderPanel();
    const brand = host!.querySelector<HTMLSelectElement>("#social-brand")!;
    expect(brand.value).toBe("");
    const connect = [...host!.querySelectorAll<HTMLButtonElement>("button")].find((b) => b.textContent === "Connect")!;
    expect(connect.disabled).toBe(true);
    expect([...brand.options].map((o) => o.textContent)).toEqual(["Choose a brand", "brand-b", "main", "Other brand…"]);
  });

  it("connects another provider for a known brand in its language", async () => {
    vi.mocked(api.getSocialApp).mockResolvedValue({ configured: true, client_id_hint: "x", updated_at: 1 });
    vi.mocked(api.listSocialAccounts).mockResolvedValue({ accounts: [{
      brand_id: "brand-b", locale: "en", provider: "youtube", remote_account_id: "channel-2",
      status: "connected", token_expiry: null, last_verified_at: 1, publisher_mode: "direct",
    }] });
    const startOAuth = vi.spyOn(api, "startSocialOAuth").mockResolvedValue({ authorize_url: "about:blank" });
    vi.spyOn(window, "confirm").mockReturnValue(true);
    await renderPanel();
    const brand = host!.querySelector<HTMLSelectElement>("#social-brand")!;
    const providerSelect = host!.querySelector<HTMLSelectElement>("#social-provider")!;
    await act(async () => {
      brand.value = "brand-b";
      brand.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {
      providerSelect.value = "facebook";
      providerSelect.dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(host!.querySelector<HTMLInputElement>("#social-locale")!.value).toBe("en");
    const form = brand.closest("form")!;
    await act(async () => {
      form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));
      await new Promise((resolve) => window.setTimeout(resolve, 0));
    });
    expect(window.confirm).toHaveBeenCalledWith("Connect Facebook Page for brand-b (EN)?");
    expect(startOAuth).toHaveBeenCalledWith("meta", expect.objectContaining({ provider: "facebook", brand_id: "brand-b", locale: "en" }));
  });
});
