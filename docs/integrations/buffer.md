# Buffer publishing

The bundled **Buffer** integration (`lynewright.integration.buffer`, contract `lynewright.social.buffer`) posts an approved video to the social channels linked in your Buffer account: YouTube, Instagram, Facebook and TikTok. It uses Buffer's GraphQL API at `https://api.buffer.com` with your personal API key.

## 1. Store the API key once

1. In Buffer, open **publish.buffer.com → Settings → API** and create a personal API key.
2. In the Lynewright dashboard, open **Settings → Credentials** and add a credential:
   - **Name:** `buffer_api_key` (exactly this name)
   - **Kind:** token
   - **Secret:** paste the key
3. Save. The key is encrypted with the platform secret store. The dashboard only ever shows its name and status.

To rotate the key, save a new secret under the same name. To remove it, delete the credential (the dashboard asks you to type its name).

Lines, plans, run variables, stage outputs, logs, Telegram messages and MCP results only ever contain the name `buffer_api_key`. The adapter reads the key inside a guarded callback that refuses any result containing it. The key is sent only as `Authorization: Bearer …` to `api.buffer.com`, together with Lynewright's own descriptive User-Agent.

## 2. Enable the integration

Enable the bundled **Buffer** integration (dashboard **Integrations**, or `integrations.prepare_bundled_enable` then `integrations.enable_bundled` over MCP). Enabling requires a human approval.

## Operations

| Operation | Risk | What it does |
| --- | --- | --- |
| `list_channels` | READ_ONLY | Reads `account { organizations }`, then `channels(input:{organizationId})` for each organization. Returns `id`, `name`, `service`. |
| `publish_video` | PUBLICATION | Posts one video to every linked supported channel. It must come after a `gate:review` stage. |

### `publish_video` input

| Field | Required | Notes |
| --- | --- | --- |
| `video` | yes | Managed video media id (`med_…`), or an artifact object with `media_id`, such as `{{stages.render.output.artifacts.0}}`. |
| `metadata` | yes | SEO document: `youtube.title/description/tags`, `instagram.caption`, `facebook.caption`, `tiktok.caption`, `hashtags`. |
| `services` | no | Filter: any of `youtube`, `instagram`, `facebook`, `tiktok`. By default, all linked channels. |
| `mode` | no | `shareNow` (default) or `addToQueue`. |
| `thumbnail_offset_ms` | no | Cover frame position from the start, in ms. |
| `thumbnail_from_end_ms` | no | Cover frame position back from the end, in ms. The video length is read from the MP4 header itself (videos up to 20 MB). Use this or `thumbnail_offset_ms`, not both. |
| `fail_on_partial` | no | Default `true`: when some channels fail, the successful ones are recorded and the stage fails naming the failed channels, so Retry posts only those. `false` returns `status: partial` instead. |

Without either cover field, the cover frame is at 2000 ms. The position is clamped to the video length (0 to length minus 1 ms) and sent as `thumbnailOffset` on every channel's video asset. The result's `thumbnail` field reports `offset_ms`, `source` (`default`, `offset` or `from_end`), `duration_ms`, and whether the value was clamped.

For each channel, `createPost` is sent with `schedulingType: automatic`, one video asset (`thumbnailOffset`, 2000 by default), and this metadata:

| Service | Text | Metadata |
| --- | --- | --- |
| YouTube | `youtube.description` + missing hashtags (≤5000) | `title` (≤100 characters, `<` and `>` removed), `categoryId: "22"`, `privacy: public`, `madeForKids: false`, `notifySubscribers: true`, `isAiGenerated: false` |
| Instagram | `instagram.caption` + hashtags (≤2200) | `type: reel`, `shouldShareToFeed: true`, `isAiGenerated: true` |
| Facebook | `facebook.caption` + hashtags | `type: reel` |
| TikTok | `tiktok.caption` + hashtags (≤2200) | `isAiGenerated: true` |

### Result

- `status`:
  - `published`: every channel succeeded.
  - `partial`: some channels failed (only with `fail_on_partial: false`). Each failed post carries Buffer's `MutationError` message.
  - `nothing_to_publish`: no supported channel is linked. This is a clean no-op, not an error.
- `posts[]`: `channel_id`, `channel_name`, `service`, `ok`, `post_id`, `post_status`, `due_at`, or `error`.
- `media_link`: `link_hash_sha256`, `expires_in_seconds`, `revoked`. The public URL itself is never returned.

If every channel fails, the stage fails and the media link is revoked at once.

Retrying the stage with the same host idempotency key skips channels that already received the post: a per-key ledger is kept in integration storage.

## Public media link

Buffer has no upload endpoint. It fetches the video from a public HTTPS URL when the post goes out. `publish_video` issues one dedicated link with these properties:

- **Scope:** covers exactly one media item in the line's project.
- **Purpose:** `publication:lynewright.integration.buffer`. Only `publication` purposes may live past 24 hours, up to **72 hours**.
- **Lifetime:** not tied to the run, because a finished run must not cut off a queued post. The link expires on its own and can be revoked like any media link.
- **HTTPS:** `LYNEWRIGHT_PUBLIC_URL` must be HTTPS. Otherwise the link is revoked and the stage refuses.

## Approval

`publish_video` is `risk_class: PUBLICATION` and declares `requires_review_gate`. Saving or planning a line whose publish stage has no earlier `gate:review` stage is refused, so nothing publishes without a human approval in the line. A direct MCP call is a PUBLICATION action and follows the operator approval policy.

## Rate limits

The Buffer Free plan allows 150 requests per 15 minutes. A `429` response with `Retry-After` of 20 seconds or less is retried once after that wait. A longer wait fails the stage with the time to retry. One publish costs 2 requests plus 1 per channel.

## Time budget

`publish_video` has a 150-second execution budget. One publish makes 2 channel-list calls plus one `createPost` per channel, each limited to 30 seconds, and at most one 20-second rate-limit wait. The ledger is written after every successful post, so even an interrupted publish never posts twice to a channel on retry.

## Example line stages

```text
{"id": "approve_publish", "kind": "gate:review",
 "items_template": ["{{stages.render.output.artifacts.0}}"]},
{"id": "publish", "kind": "operation", "contract": "lynewright.social.buffer",
 "operation": "publish_video", "timeout_seconds": 120,
 "args_template": {"video": "{{stages.render.output.artifacts.0}}",
                   "metadata": "{{stages.seo.output.document}}",
                   "mode": "shareNow"}}
```
