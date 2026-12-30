import fs from "node:fs";
import path from "node:path";
import { test, expect, type Page } from "@playwright/test";
import type { LayoutFinding } from "../src/lib/layoutAudit";

/**
 * Layout walk: every page, every tab on it and every form it opens, at three
 * widths. A screen fails when something overlaps, pokes out of its box, is
 * squeezed, or makes the page scroll sideways (src/lib/layoutAudit.ts).
 * A new page only needs to be added to `routes`.
 */
const routes = ["/overview", "/start", "/lines", "/apps", "/runs", "/reviews", "/integrations", "/catalogue", "/settings", "/settings/operator", "/settings/telegram",
  "/settings/logs", "/settings/users", "/settings/assistants", "/settings/credentials", "/settings/media", "/settings/limits", "/settings/resources",
  "/settings/social", "/settings/health", "/settings/projects", "/help", "/account", "/design"];
const widths = [{ name: "desktop", width: 1366, height: 850 }, { name: "tablet", width: 900, height: 800 }, { name: "phone", width: 375, height: 812 }];
// Buttons that open a form without changing anything.
const openers = /^(Add|New|Create|Define|Edit|Connect|Invite)\b/;

function envFileValue(name: string): string {
  for (const filename of [path.resolve("../.env"), path.resolve(".env")]) {
    if (!fs.existsSync(filename)) continue;
    const line = fs.readFileSync(filename, "utf8").split(/\r?\n/).find((entry) => entry.startsWith(`${name}=`));
    if (line) return line.slice(name.length + 1).replace(/^['"]|['"]$/g, "");
  }
  return "";
}
const email = process.env.LYNEWRIGHT_SCREENSHOT_EMAIL ?? process.env.LYNEWRIGHT_BOOTSTRAP_EMAIL ?? envFileValue("LYNEWRIGHT_BOOTSTRAP_EMAIL");
const password = process.env.LYNEWRIGHT_SCREENSHOT_PASSWORD ?? process.env.LYNEWRIGHT_BOOTSTRAP_PASSWORD ?? envFileValue("LYNEWRIGHT_BOOTSTRAP_PASSWORD");

async function audit(page: Page): Promise<LayoutFinding[]> {
  return page.evaluate(async () => (await import("/src/lib/layoutAudit.ts")).auditLayout());
}
const line = (finding: LayoutFinding) => `${finding.kind}: ${finding.what}${finding.other ? ` <> ${finding.other}` : ""} (${finding.by ?? ""})`;

for (const size of widths) {
  test(`no screen overlaps or overflows at ${size.name} width`, async ({ page }) => {
    test.setTimeout(600_000);
    await page.setViewportSize({ width: size.width, height: size.height });
    page.setDefaultTimeout(5_000);
    await page.goto("/overview");
    const emailField = page.getByLabel("Email");
    if (await emailField.isVisible().catch(() => false)) {
      // The sign-in card is a screen too: nothing may overlap, and its button fills the card.
      const signIn = page.getByRole("button", { name: "Sign in" });
      const [buttonBox, fieldBox] = [await signIn.boundingBox(), await emailField.boundingBox()];
      expect(await audit(page), "sign-in page").toEqual([]);
      expect(Math.round(buttonBox?.width ?? 0), "sign-in button fills the card").toBe(Math.round(fieldBox?.width ?? -1));
      await emailField.fill(email);
      await page.getByLabel("Password").fill(password);
      await page.getByRole("button", { name: "Sign in" }).click();
    }
    await expect(page.locator("#main-content")).toBeVisible();

    const problems: string[] = [];
    let views = 0;
    const check = async (label: string) => {
      views += 1;
      for (const finding of await audit(page)) problems.push(`${label} — ${line(finding)}`);
    };
    for (const route of routes) {
      await page.goto(route);
      await expect(page.locator("#main-content")).toBeVisible();
      await page.waitForTimeout(900); // pages poll, so the network never goes quiet
      const tabs = page.locator("main [role='tab']");
      const tabCount = await tabs.count();
      for (let index = 0; index < Math.max(tabCount, 1); index += 1) {
        let label = route;
        if (tabCount) {
          const tab = tabs.nth(index);
          label = `${route} › ${(await tab.innerText({ timeout: 2_000 }).catch(() => String(index))).trim()}`;
          await tab.click({ timeout: 2_000 }).catch(() => undefined);
          await page.waitForTimeout(400);
        }
        await check(label);
        const buttons = page.locator("main button:visible");
        const names = (await buttons.allInnerTexts()).map((name) => name.trim());
        for (const name of [...new Set(names)].filter((entry) => openers.test(entry)).slice(0, 3)) {
          await page.locator("main button:visible", { hasText: name }).first().click({ timeout: 1_500 }).catch(() => undefined);
          await page.waitForTimeout(300);
          const dialog = page.locator("[role='dialog']").last();
          if (await dialog.isVisible().catch(() => false)) {
            await check(`${label} › ${name}`);
            await page.keyboard.press("Escape");
            await page.waitForTimeout(150);
          }
          if (await page.locator("[role='dialog']").first().isVisible().catch(() => false)) { await page.goto(route); if (tabCount) await tabs.nth(index).click({ timeout: 2_000 }).catch(() => undefined); }
        }
      }
    }
    console.log(`${size.name}: ${views} views checked, ${problems.length} finding(s)`);
    expect(problems, problems.join("\n")).toEqual([]);
  });
}
