// SPDX-License-Identifier: AGPL-3.0-or-later
// Makes docs/assets/social-preview.png (1280 x 640), the picture shown when somebody shares a link to the repository.
// GitHub: Settings > General > Social preview.
import fs from "node:fs";
import path from "node:path";
import { chromium } from "@playwright/test";

const assets = path.resolve("../docs/assets");
const data = (name, mime) => `data:${mime};base64,${fs.readFileSync(path.join(assets, name)).toString("base64")}`;
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 640 } });
const cards = [["Study market", 0, 0], ["Check website", 1, 0], ["Write texts", 2, 0], ["Make pictures", 2, 1], ["You approve", 1, 1], ["Launch ads", 0, 1], ["Watch results", 0, 2], ["Find weak ads", 1, 2], ["You approve", 2, 2]];
const place = (column, row) => [column * 204, row * 164];
const card = ([label, column, row]) => {
  const [x, y] = place(column, row), person = label === "You approve";
  return `<rect x="${x + 2}" y="${y + 2}" width="172" height="104" rx="14" fill="${person ? "#fdeee8" : "#ffffff"}" stroke="${person ? "#F06A3B" : "#cfd3dc"}" stroke-width="${person ? 3 : 1.5}"/>
<text x="${x + 88}" y="${y + 61}" text-anchor="middle" font-size="21" font-weight="600" fill="${person ? "#b8431b" : "#172033"}">${label}</text>`;
};
const arrow = (from, to) => {
  const [x1, y1] = place(from[1], from[2]), [x2, y2] = place(to[1], to[2]);
  if (x1 === x2) return `<path d="M${x1 + 88} ${y1 + 108}V${y2 - 3}"/>`;
  return x2 > x1 ? `<path d="M${x1 + 177} ${y1 + 54}H${x2 - 3}"/>` : `<path d="M${x1 - 1} ${y1 + 54}H${x2 + 179}"/>`;
};
const steps = `<svg width="600" height="450" font-family="Inter, Segoe UI, Helvetica, Arial, sans-serif"><defs><marker id="a" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="6" markerHeight="6" orient="auto"><path d="M0 0 8 4 0 8z" fill="#46506a"/></marker></defs>
<g fill="none" stroke="#46506a" stroke-width="2.4" marker-end="url(#a)">${cards.slice(1).map((next, index) => arrow(cards[index], next)).join("")}</g>${cards.map(card).join("")}</svg>`;
await page.setContent(`<!doctype html><style>
  body{margin:0;width:1280px;height:640px;overflow:hidden;position:relative;background:#f7f6f3;color:#172033;font-family:Inter,"Segoe UI",Helvetica,Arial,sans-serif}
  .text{position:absolute;left:64px;top:76px;width:500px}
  .text img{height:60px;display:block}
  h1{font-size:44px;white-space:nowrap;line-height:1.12;letter-spacing:-1.2px;margin:46px 0 22px}
  p{font-size:25px;line-height:1.4;margin:0;color:#46506a}
  .foot{position:absolute;left:64px;bottom:58px;font-size:21px;font-weight:600;color:#b8431b}
  svg{position:absolute;left:624px;top:76px}
</style><div class="text"><img src="${data("wordmark-light.svg", "image/svg+xml")}" alt="">
<h1>Find projects on GitHub.<br>Join them for one goal.</h1><p>Do not build everything from scratch. One workflow, and you approve what matters.</p></div>
<div class="foot">Open source · Self-hosted · MCP</div>${steps}`);
await page.waitForTimeout(300);
await page.screenshot({ path: path.join(assets, "social-preview.png") });
await browser.close();
