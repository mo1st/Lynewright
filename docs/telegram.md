# Telegram

Lynewright can send reviews waiting, failed runs and finished runs to your Telegram, and its message agent can answer you there. Setting it up takes about a minute and needs no terminal, no public address and no webhook.

## Connect

Open **Settings → Telegram** and follow the three steps:

1. **Create your bot.** In Telegram, open @BotFather, send `/newbot`, choose a name, and paste the token it gives you. Lynewright checks the token with Telegram right away.
2. **Link your Telegram account.** Press **Open in Telegram** (or scan the QR code with your phone) and tap **Start**. The panel turns green by itself. The link is single-use, works only for you, and expires after 10 minutes.
3. **Choose what you hear about.** Switch off anything you don't want, then press **Send test message**.

Each person links their own account the same way. **Unlink** stops one account; **Disconnect Telegram** (under Advanced) removes the bot and every link.

## Approve production line review gates in Telegram

For a line that uses manual `gate:review` stages, set `review_by` to `telegram` (also available in the line's Settings). Lynewright sends the linked project chat the review summary, available managed-media previews, and **Approve** / **Reject** buttons. The run records the Telegram decision and continues or ends as rejected. The dashboard review queue and assistant review tools cannot decide these Telegram-only gates.

Lynewright requires an enabled Telegram bot connection and a linked reviewer in the same project before it starts a Telegram-only line. This prevents a run from reaching a review gate with nowhere to send the approval request. This policy applies to generic `gate:review` stages; integration-specific operation reviews continue to use their declared review flow.

## Fix a failed run from Telegram

When a production line run fails and its project has a linked Telegram chat, the chat receives one message with:

- **Stage:** the line, the failed stage and its operation.
- **What went wrong:** the cause in plain words, for example "The step took too long and Lynewright stopped waiting for it." or "The AI or remote service is rate-limited (429) or out of quota."
- **Suggested:** the choice that usually fixes it, for example "Retry usually fixes a timeout." or "Retry will fail the same way. Fix the line in the dashboard, then Restart run."
- **Details:** the short original error. Tracebacks are reduced to their last line, and token-like values are hidden.

Common causes it recognises: timeouts, lost contact with an integration runner, a disconnected runner, rate limits and quotas (429), rejected credentials (401/403), temporary service errors (5xx), AI answers in the wrong format, missing outputs from an earlier stage, executor limits, and a line edited during the run.

The message has three buttons:

- **Retry this step**: retries the failed stage, the same as **Retry failed step** in the dashboard.
- **Restart run**: starts a new run of the same line, at its current revision, with the same variables and a fresh `invocation_key`.
- **Cancel run**: closes the failed run as cancelled.

Who can press them follows the review-gate rule. Only a Telegram account with an active link in the same project, on the bot that sent the message, can act.

Each message acts once. A second tap, or a tap after the run has moved on, changes nothing and explains why. If the action fails, the buttons stay usable.

After a successful action, the message loses its buttons and the chat gets a reply with the result. If the retried stage fails again, a new message arrives.

Without a linked chat, the plain "Run failed" notice with the dashboard link is sent instead.

## How messages arrive

- **Polling (default).** Lynewright asks Telegram for new messages every few seconds. This works on a laptop or a server with no public address.
- **Webhook.** If `LYNEWRIGHT_PUBLIC_URL` is a public `https://` address, **Advanced → Use webhook** has Telegram push messages instead. Lynewright registers the webhook and its secret with Telegram itself; switching back to polling removes it.

## Turning Telegram off

Telegram is on by default, but nothing contacts Telegram until a bot is connected. To switch it off for the whole server, set `LYNEWRIGHT_TELEGRAM_ENABLED=0` in `.env` and run the installer again.
