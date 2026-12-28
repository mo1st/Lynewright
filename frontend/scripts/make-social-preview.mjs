// SPDX-License-Identifier: AGPL-3.0-or-later
// Makes docs/assets/social-preview.png (1280 x 640), the picture shown when somebody shares a link to the repository.
// It uses docs/assets/screens/review.png, so run capture-demo.mjs first. GitHub: Settings > General > Social preview.
import fs from "node:fs";
import path from "node:path";
import { chromium } from "@playwright/test";

const assets = path.resolve("../docs/assets");
const data = (name, mime) => `data:${mime};base64,${fs.readFileSync(path.join(assets, name)).toString("base64")}`;
const browser = await chromium.launch();
const page = await browser.newPage({ viewport: { width: 1280, height: 640 } });
await page.setContent(`<!doctype html><style>
  body{margin:0;width:1280px;height:640px;overflow:hidden;position:relative;background:#f7f6f3;color:#172033;font-family:Inter,"Segoe UI",Helvetica,Arial,sans-serif}
  .text{position:absolute;left:64px;top:76px;width:500px}
  .text img{height:60px;display:block}
  h1{font-size:49px;line-height:1.12;letter-spacing:-1.2px;margin:46px 0 22px}
  p{font-size:25px;line-height:1.4;margin:0;color:#46506a}
  .foot{position:absolute;left:64px;bottom:58px;font-size:21px;font-weight:600;color:#b8431b}
  .shot{position:absolute;left:610px;top:76px;width:900px;border-radius:14px;border:1px solid #cfd3dc;box-shadow:0 24px 60px rgba(23,32,51,.22)}
</style><div class="text"><img src="${data("wordmark-light.svg", "image/svg+xml")}" alt="">
<h1>Automation that asks before it acts</h1><p>Connect APIs, open-source tools and AI models into lines. You approve what matters.</p></div>
<div class="foot">Open source · Self-hosted · MCP</div><img class="shot" src="${data("screens/review.png", "image/png")}" alt="">`);
await page.waitForTimeout(300);
await page.screenshot({ path: path.join(assets, "social-preview.png") });
await browser.close();
