# Make the pictures and the film again

The README and `docs/demos.md` show the real dashboard. Make the pictures again when a screen changes.

Use an empty installation that you throw away afterwards. The script starts and approves demo runs in it, and everything on the screen ends up in public pictures: no real names, addresses, keys or data.

1. Start a new installation with `LYNEWRIGHT_DEMO=1` and the sign-in email `you@example.com`. Wait three minutes, so that the first health check is done.
2. Install `ffmpeg`, then run `npm ci` and `npx playwright install chromium` in `frontend/`.
3. Set `LYNEWRIGHT_SCREENSHOT_BASE_URL` (for example `http://127.0.0.1:8080`), `LYNEWRIGHT_SCREENSHOT_EMAIL` and `LYNEWRIGHT_SCREENSHOT_PASSWORD`.
4. In `frontend/`, run `node scripts/capture-demo.mjs`. It writes to `docs/assets/screens/`.
5. Run `node scripts/make-social-preview.mjs` for the picture of shared links.
6. Look at every picture in full size before you commit it. Then remove the installation.

`demo.gif` must stay below 1 MB, so that the README opens quickly.

## What to enter on GitHub

These are settings of the repository, not files.

- **Description:** Don't build it from scratch: find open-source projects on GitHub and join several of them, with APIs and AI models, into one workflow that asks you before it acts. Self-hosted workflow automation. Control it from a dashboard, or just by chatting in the Gemini or ChatGPT app (MCP).
- **Topics:** `workflow-automation`, `automation`, `self-hosted`, `human-in-the-loop`, `mcp`, `mcp-server`, `model-context-protocol`, `ai-agents`, `ai-assistant`, `gemini`, `chatgpt`, `workflow-engine`, `orchestration`, `pipeline`, `approval-workflow`, `no-code`, `fastapi`, `react`, `docker`, `open-source`
- **Social preview** (Settings, General): `docs/assets/social-preview.png`
- **Private vulnerability reporting** (Settings, Security): on, because `SECURITY.md` points to it.
