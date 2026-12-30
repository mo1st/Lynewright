/** @vitest-environment jsdom */
import { afterEach, expect, it, vi } from "vitest";
import { fakeServer } from "../apps/fixtures/server";
import { click, render } from "../../lib/testRender";
import { ToastProvider } from "../ui";
import { CredentialManagementPanel } from "./CredentialManagementPanel";

let current: Awaited<ReturnType<typeof render>> | null = null;
afterEach(() => { current?.unmount(); document.body.innerHTML = ""; vi.unstubAllGlobals(); });
const settle = () => click(document.body);
const press = async (name: string) => { await click([...document.querySelectorAll<HTMLButtonElement>("button")].find((item) => item.textContent === name)); await settle(); };

it("shows which workspaces may use a credential and saves the complete list", async () => {
  const path = "/api/settings/credentials/mail.key/workspaces";
  const known = [{ id: "ten_default", name: "Main", allowed: true }, { id: "ten_2", name: "Guests", allowed: false }];
  const server = fakeServer({ "GET /api/settings/credentials": [{ name: "mail.key", kind: "token", configured: true }], [`GET ${path}`]: known, [`PUT ${path}`]: known });
  vi.stubGlobal("fetch", vi.fn(server.fetcher));
  current = await render(<ToastProvider><CredentialManagementPanel /></ToastProvider>);
  await settle();
  await press("Who may use it");
  const boxes = [...document.querySelectorAll<HTMLInputElement>("input[type='checkbox']")];
  expect(boxes.map((box) => box.checked)).toEqual([true, false]);
  await click(boxes[1]); await press("Save");
  expect(server.sent("PUT", path)).toEqual([{ tenant_ids: ["ten_default", "ten_2"] }]);
});

it("names integrations that only declare a credential, and still lets an administrator remove it", async () => {
  const item = { name: "mail.key", kind: "token", configured: true };
  const answers = { "GET /api/settings/credentials": [item], "GET /api/settings/credentials/mail.key/references": [{ consumer: "integration_declaration", label: "int.search / Search" }], "DELETE /api/settings/credentials/mail.key": {} };
  const server = fakeServer(answers);
  vi.stubGlobal("fetch", vi.fn(server.fetcher));
  current = await render(<ToastProvider><CredentialManagementPanel /></ToastProvider>);
  await settle();
  await press("Remove");
  expect(document.body.textContent).toContain("int.search / Search"); expect(document.body.textContent).not.toContain("still used by");
  await press("Remove credential");
  expect(server.sent("DELETE", "/api/settings/credentials/mail.key")).toHaveLength(1);
});
