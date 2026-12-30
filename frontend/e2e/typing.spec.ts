import { test, expect, type Locator, type Page } from "@playwright/test";

/**
 * Typing walk: every page, every tab on it and every form it opens. Each box gets a few letters,
 * one by one, from the keyboard. A box fails when it loses the cursor, is built again, or does
 * not show what was typed. A new page only needs to be added to `routes`.
 */
// This line comes with LYNEWRIGHT_DEMO=1.
const demo = "demo-write-review-format-notify";
const routes = ["/start", "/apps", "/lines", "/lines?line_id=new&edit=1", `/lines?line_id=${demo}&edit=1`, `/lines/${demo}`, "/runs", "/reviews", "/integrations", "/catalogue", "/settings", "/settings/operator", "/settings/telegram",
  "/settings/logs", "/settings/users", "/settings/assistants", "/settings/credentials", "/settings/media", "/settings/limits", "/settings/resources",
  "/settings/social", "/settings/health", "/settings/projects", "/help", "/account", "/design"];
// Buttons that open a form without changing anything.
const openers = /^(Add|New|Create|Define|Edit|Connect|Invite|Start run|Start a run|From link|Import|Manual|Upload|Hold)\b/;
const email = process.env.LYNEWRIGHT_SCREENSHOT_EMAIL ?? process.env.LYNEWRIGHT_BOOTSTRAP_EMAIL ?? "";
const password = process.env.LYNEWRIGHT_SCREENSHOT_PASSWORD ?? process.env.LYNEWRIGHT_BOOTSTRAP_PASSWORD ?? "";
const BOXES = "textarea:visible, input:not([type]):visible, input[type=text]:visible, input[type=search]:visible, input[type=email]:visible, input[type=url]:visible, input[type=password]:visible, input[type=number]:visible";

/** Pages poll, so the network never goes quiet: wait until nothing says that it is loading. */
async function ready(page: Page): Promise<void> {
  await page.waitForTimeout(500);
  await page.waitForFunction(() => { const main = document.querySelector("main"); return main && main.innerText.length > 40 && !/Loading|Checking/.test(main.innerText); }, undefined, { timeout: 8_000 }).catch(() => undefined);
  await page.waitForTimeout(300);
}

/** Type into one box and say what went wrong, or nothing. */
async function typeInto(page: Page, box: Locator): Promise<string> {
  const target = await box.elementHandle({ timeout: 1_500 }).catch(() => null);
  if (!target || !(await target.isEditable().catch(() => false))) return "skipped";
  const numeric = await target.evaluate((node) => (node as HTMLInputElement).type === "number");
  await target.click({ timeout: 1_500 }).catch(() => target.focus());
  await page.keyboard.press("End");
  const before = await target.inputValue();
  for (const letter of numeric ? "12" : "abc") {
    await page.keyboard.type(letter);
    await page.waitForTimeout(40);
    const state = await target.evaluate((node) => ({ there: node.isConnected, cursor: document.activeElement === node }));
    if (!state.there) return `was built again after "${letter}"`;
    if (!state.cursor) return `lost the cursor after "${letter}"`;
  }
  const limited = await target.evaluate((node) => { const max = (node as HTMLInputElement).maxLength; return max >= 0 && (node as HTMLInputElement).value.length >= max; });
  const after = await target.inputValue();
  return limited || numeric || after.length === before.length + 3 ? "" : `shows ${JSON.stringify(after.slice(-20))} after typing abc`;
}

test("every box keeps the cursor and the text while typing", async ({ page }) => {
  test.setTimeout(600_000);
  page.setDefaultTimeout(5_000);
  await page.setViewportSize({ width: 1366, height: 850 });
  await page.goto("/overview");
  if (await page.getByLabel("Email").isVisible({ timeout: 5_000 }).catch(() => false)) {
    await page.getByLabel("Email").fill(email);
    await page.getByLabel("Password").fill(password);
    await page.getByRole("button", { name: "Sign in" }).click();
  }
  await expect(page.locator("#main-content")).toBeVisible();

  const problems = new Set<string>();
  const seen = new Set<string>();
  let boxes = 0;
  const check = async (label: string) => {
    const dialog = page.locator("[role='dialog']").last();
    const scope = await dialog.isVisible().catch(() => false) ? dialog : page.locator("main");
    await scope.locator("details:not([open]) > summary").evaluateAll((items) => items.forEach((item) => { (item.parentElement as HTMLDetailsElement).open = true; })).catch(() => undefined);
    const count = await scope.locator(BOXES).count();
    for (let index = 0; index < count; index += 1) {
      const box = scope.locator(BOXES).nth(index);
      const name = await box.evaluate((node) => (node as HTMLInputElement).labels?.[0]?.textContent?.slice(0, 40) || node.getAttribute("aria-label") || node.id, undefined, { timeout: 1_500 }).catch(() => `box ${index + 1}`);
      if (seen.has(`${label} ${name} ${index}`)) continue;
      seen.add(`${label} ${name} ${index}`);
      const result = await typeInto(page, box);
      if (result === "skipped") continue;
      boxes += 1;
      if (process.env.LYNEWRIGHT_E2E_LIST) console.log(`BOX ${label}: ${name.trim()}${result ? ` — ${result}` : ""}`);
      if (result) problems.add(`${label}: "${name.trim()}" ${result}`);
    }
  };
  for (const route of routes) {
    await page.goto(route);
    await expect(page.locator("#main-content")).toBeVisible();
    await ready(page);
    const tabs = page.locator("main [role='tab']");
    const tabCount = await tabs.count();
    for (let index = 0; index < Math.max(tabCount, 1); index += 1) {
      const start = async () => { await page.goto(route); await ready(page); if (tabCount) await tabs.nth(index).click({ timeout: 2_000 }).catch(() => undefined); await page.waitForTimeout(250); };
      if (index) await start(); else if (tabCount) await tabs.nth(0).click({ timeout: 2_000 }).catch(() => undefined);
      const label = tabCount ? `${route} › ${(await tabs.nth(index).innerText({ timeout: 2_000 }).catch(() => String(index))).trim().replace(/\s+/g, " ")}` : route;
      const names = (await page.locator("main button:visible").allInnerTexts()).map((name) => name.trim());
      await check(label);
      for (const name of [...new Set(names)].filter((entry) => openers.test(entry)).slice(0, 5)) {
        await start();
        await page.locator("main button:visible", { hasText: name }).first().click({ timeout: 1_500 }).catch(() => undefined);
        await page.waitForTimeout(350);
        await check(`${label} › ${name}`);
        // A window may offer a choice first, such as the ways to add an integration.
        const choices = page.locator("[role='dialog'] button:visible");
        const inner = await page.locator("[role='dialog'] textarea, [role='dialog'] input").count() ? [] : (await choices.allInnerTexts()).map((entry) => entry.trim().split("\n")[0]).filter((entry) => openers.test(entry));
        for (const choice of inner) {
          await start();
          await page.locator("main button:visible", { hasText: name }).first().click({ timeout: 1_500 }).catch(() => undefined);
          await choices.filter({ hasText: choice }).first().click({ timeout: 1_500 }).catch(() => undefined);
          await page.waitForTimeout(350);
          await check(`${label} › ${name} › ${choice}`);
        }
      }
    }
  }
  console.log(`${boxes} boxes typed in, ${problems.size} problem(s)`);
  expect([...problems], [...problems].join("\n")).toEqual([]);
});
