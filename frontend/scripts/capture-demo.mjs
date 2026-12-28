// SPDX-License-Identifier: AGPL-3.0-or-later
// Makes the pictures of the README and docs/demos.md from a running Lynewright with the demo lines.
// Use an empty, temporary installation: the script starts and approves demo runs in it. See tools/release/capture_demo.md.
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { chromium } from "@playwright/test";

const base = process.env.LYNEWRIGHT_SCREENSHOT_BASE_URL ?? "http://127.0.0.1:5173";
const email = process.env.LYNEWRIGHT_SCREENSHOT_EMAIL ?? "";
const password = process.env.LYNEWRIGHT_SCREENSHOT_PASSWORD ?? "";
const out = path.resolve(process.env.LYNEWRIGHT_SCREENSHOT_DIR ?? "../docs/assets/screens");
if (!email || !password) throw new Error("Set LYNEWRIGHT_SCREENSHOT_EMAIL and LYNEWRIGHT_SCREENSHOT_PASSWORD.");
fs.mkdirSync(out, { recursive: true });
const frames = fs.mkdtempSync(path.join(os.tmpdir(), "lynewright-frames-"));
const film = [];

const browser = await chromium.launch();
const context = await browser.newContext({ viewport: { width: 1280, height: 760 }, deviceScaleFactor: 1.5, colorScheme: "light", reducedMotion: "reduce" });
const page = await context.newPage();
page.setDefaultTimeout(20_000);

const settle = async () => { await page.waitForLoadState("networkidle", { timeout: 2500 }).catch(() => undefined); await page.waitForTimeout(400); };
const open = async (route) => { await page.goto(base + route); await settle(); };
const still = (name) => page.screenshot({ path: path.join(out, `${name}.png`) });
const closeToasts = async () => { for (const item of await page.getByRole("button", { name: /dismiss|close notification/i }).all()) await item.click().catch(() => undefined); };

/** One picture of the film, with a line of text under it. The page gets taller for it, so the text hides nothing. */
async function frame(text, seconds) {
  await page.setViewportSize({ width: 1280, height: 824 }); await page.waitForTimeout(200);
  await page.evaluate((words) => {
    const bar = document.createElement("div");
    bar.id = "capture-caption"; bar.textContent = words;
    bar.style.cssText = "position:fixed;inset:auto 0 0 0;z-index:99999;padding:16px 24px;background:#172033;color:#fff;font:600 22px Inter,Segoe UI,sans-serif;text-align:center";
    document.body.append(bar);
  }, text);
  const file = path.join(frames, `${String(film.length).padStart(2, "0")}.png`);
  await page.screenshot({ path: file });
  film.push({ file, seconds });
  await page.evaluate(() => document.getElementById("capture-caption")?.remove());
  await page.setViewportSize({ width: 1280, height: 760 });
}

async function start(line, values = {}) {
  await open(`/lines/${line}`);
  await page.getByRole("button", { name: "Start run" }).first().click();
  const dialog = page.getByRole("dialog");
  let row = 0;
  for (const [name, value] of Object.entries(values)) {
    await dialog.locator(`#line-var-name-${row}`).fill(name);
    await dialog.locator(`#line-var-value-${row}`).fill(value);
    row += 1;
  }
  return async () => { await dialog.getByRole("button", { name: "Start run" }).click(); await page.waitForURL(/\/runs\//); };
}
const waitFor = async (text) => { await page.locator("#main-content").getByText(text, { exact: true }).first().waitFor({ timeout: 30_000 }); await settle(); };
const finished = async () => { await page.getByRole("button", { name: "Cancel" }).waitFor({ state: "detached", timeout: 30_000 }); await waitFor(/^(Done|Partly done)$/); };
const approve = async (line) => {
  await open("/reviews");
  await page.getByRole("button", { name: line }).first().click(); await settle();
  await page.getByRole("button", { name: "Approve", exact: true }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Approve", exact: true }).click();
  await page.getByRole("dialog").waitFor({ state: "hidden" }); await settle();
};

try {
  await page.goto(`${base}/overview`);
  await page.getByLabel("Email").fill(email);
  await page.getByLabel("Password").fill(password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.locator("#main-content").waitFor(); await settle();

  // A new installation has not checked itself yet; the overview is clearer after the first check.
  for (let tries = 0; tries < 20 && await page.getByText("Nothing is being watched").count(); tries += 1) { await page.waitForTimeout(5000); await open("/overview"); }

  await open("/lines"); await frame("1. Choose a line: a list of steps you can run again and again", 3);
  let go = await start("demo-check-pages-review-notify");
  await page.getByRole("button", { name: "Cancel" }).click(); await settle();
  await still("line"); await frame("2. This one checks web pages, keeps the slow ones and asks you", 3.5);
  go = await start("demo-check-pages-review-notify");
  await frame("3. Start it", 2);
  await go(); const run = page.url();
  await waitFor("Waiting"); await closeToasts();
  await frame("4. It works on its own, then waits for a person", 3);
  await open("/reviews"); await page.getByRole("button", { name: /check pages/ }).first().click(); await settle();
  await still("review"); await frame("5. You see what was found, and you decide", 4);

  const next = await start("demo-write-review-format-notify", { topic: "remote work" });
  await still("start-run"); await next(); await waitFor("Waiting");
  await (await start("demo-list-for-each-review-notify"))(); await waitFor("Waiting");
  const items = page.url();
  await open("/overview"); await still("overview");

  await approve(/check pages/);
  await page.goto(run); await finished(); await closeToasts();
  await still("run-done"); await frame("6. The line finishes. Every step stays on record", 3.5);
  await approve(/list → for each/);
  await page.goto(items); await finished();
  const tab = page.getByRole("tab", { name: "Items" }); if (await tab.count()) await tab.click();
  await settle(); await closeToasts(); await still("items");
  await open("/integrations"); await page.getByText("Demo Writer").first().waitFor(); await settle(); await still("integrations");

  const phone = await browser.newContext({ viewport: { width: 390, height: 780 }, deviceScaleFactor: 2, colorScheme: "dark", storageState: await context.storageState() });
  const small = await phone.newPage();
  await small.goto(`${base}/reviews`); await small.locator("#main-content").waitFor(); await small.waitForTimeout(1500);
  await small.getByRole("button", { name: /write → review/ }).first().click(); await small.waitForTimeout(1500);
  await small.screenshot({ path: path.join(out, "phone-dark.png") });
} finally {
  await browser.close();
}

const list = path.join(frames, "frames.txt");
const last = film.at(-1).file.replaceAll("\\", "/");
fs.writeFileSync(list, film.map((item) => `file '${item.file.replaceAll("\\", "/")}'\nduration ${item.seconds}`).join("\n") + `\nfile '${last}'\n`);
const made = spawnSync("ffmpeg", ["-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", list, "-vf",
  "fps=4,scale=1100:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=96:stats_mode=diff[p];[b][p]paletteuse=dither=none:diff_mode=rectangle",
  "-loop", "0", path.join(out, "demo.gif")], { stdio: "inherit" });
if (made.status !== 0) throw new Error("ffmpeg could not make demo.gif. Is it installed?");
fs.rmSync(frames, { recursive: true, force: true });
console.log(fs.readdirSync(out).map((name) => `${name} ${Math.round(fs.statSync(path.join(out, name)).size / 1024)} KB`).join("\n"));
