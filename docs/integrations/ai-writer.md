# AI writer

The bundled **AI writer** integration (`lynewright.integration.ai-writer`, contract `lynewright.ai.writer`) generates one JSON document with the configured AI provider.

It is a drop-in replacement for the workspace-tools `generate_json` operation, with a longer time limit.

## Operation `generate_json`

**Input:** the same as workspace-tools `generate_json`.

```text
{"instructions": "...", "context": {...}, "schema": {...}}
```

**Output:** the same shape, so a line stage can switch contracts without changing its templates.

| Field | Content |
| --- | --- |
| `document` | The generated JSON |
| `artifacts[0]` | `artifact_id`, `sha256`, `bytes` of `generated-document.json` |
| `items[0]` | `label`, `media_id` |

## Time limits

| Path | Limit |
| --- | --- |
| AI writer | 300 s (the platform maximum for an in-process call) |
| Workspace-tools `generate_json` | 150 s (its signed package manifest; it also runs in a runner that waits at most 150 s for an AI reply) |
| Codex itself | `LYNEWRIGHT_CODEX_STRUCTURED_TIMEOUT_SECONDS` on the API and MCP services. Default 180, maximum 900. |

Use the AI writer for long or high-effort generations, such as long documents at a high reasoning effort.
