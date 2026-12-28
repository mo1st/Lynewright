# Asset search

The bundled **Asset search** integration (`lynewright.integration.asset-search`, contract `lynewright.media.asset_search`) finds openly licensed pictures for a list of entries and stores them as managed media. Each picture keeps its licence and attribution. No AI image generation is involved.

## Providers

| Provider | Key | What is kept |
| --- | --- | --- |
| Openverse (`api.openverse.org`) | none | Licences that allow commercial use: `cc0`, `pdm`, `by`, `by-sa` |
| Pexels | credential `pexels_api_key` | Pexels License (commercial use allowed). Photos only. |
| Pixabay | credential `pixabay_api_key` | Pixabay Content License (commercial use allowed) |
| BioCartoon (`mcp.biocartoon.com`) | none | Science and health drawings with an open licence |

An entry is called a *beat* here: anything with a `beat_id` and a `query`. The default order is Openverse, Pixabay, Pexels, BioCartoon, until each beat has its `max` pictures. `LYNEWRIGHT_ASSET_SEARCH_PROVIDERS` in `.env` gives another order or leaves some out, for example `pixabay,openverse`.

Without a stored key, Pexels and Pixabay are skipped, and `providers` in the output says so. To add a key, save it in **Settings → Credentials** under the exact name above.

All requests use Lynewright's guarded outbound HTTP and its own descriptive User-Agent. Nothing imitates a browser.

**Rate limits:** when a provider answers 429, it is skipped for the rest of that call, and the affected beats are listed in `missing[]` with the reason.

**Time limit:** up to 4 beats are searched at once, and each download times out after 15 seconds. The operation has a 150-second execution budget and stops searching after 115 seconds; beats it did not reach go to `missing[]` instead of failing the stage.

**Retry reuses work:** each finished beat is cached as `asset-cache-<hash>.json`, keyed by query, kind and `max`. A Retry or later run reuses those pictures without searching or downloading again; their items carry `"cached": true`. A cached picture whose bytes no longer match is searched again.

## Input

```text
{"beats": [{"beat_id": "b1", "query": "red bicycle", "kind": "photo", "max": 1}, ...]}
```

| Field | Rules |
| --- | --- |
| `beats` | 1 to 24 entries |
| `beat_id` | Unique, `[A-Za-z0-9_.-]{1,64}` |
| `query` | 2 to 120 characters |
| `kind` | `photo` (default), `illustration` or `svg` |
| `max` | 1 (default) to 3 pictures per beat |

## Checks on every file

- **HTTPS only:** each file is downloaded over HTTPS.
- **Size:** at most 8 MB per file and 19 MB per call, so `assets.zip` stays under the executor's 20 MB input limit.
- **Type:** the file's own header must be JPEG, PNG, WebP, GIF or SVG, and must agree with the declared content type.
- **SVG safety:** an SVG with scripts, event handlers, `javascript:` links, entities or external links is refused.
- **Dimensions:** width and height are read from the file header. The provider's figures are used only as a fallback.
- **No duplicates:** the same source file is never stored twice in one call.

## Output

| Field | Content |
| --- | --- |
| `assets[]` | One entry per beat: `beat_id`, `query`, `kind`, `items[]` |
| `missing[]` | Beats without enough pictures: `beat_id`, `query`, `kind`, `wanted`, `found`, `tried[]`, `reason` |
| `providers` | For each provider: `used`, `skipped: no …_api_key credential stored`, `skipped: switched off`, or `rate limited (retry after N s)` |
| `found`, `missing_count` | Counts |
| `document` | The same content as `assets.json` |
| `artifacts[0]` | `assets.json` as managed media: `artifact_id`, `media_id`, `sha256`, `bytes` |
| `bundle` | `assets.zip` as managed media: `artifact_id`, `media_id`, `sha256`, `bytes`, `files[]`. The zip holds `assets.json` and every picture under `pics/`. It is always present, even when nothing was found. |
| `artifacts[1]` | The same `assets.zip` reference without `files`, ready for an executor `input_artifacts` entry |
| `items[]` | Review labels with `media_id`, ready for a `gate:review` stage |

Each entry in `items[]` under a beat in `assets[]` has these fields:

| Field | Meaning |
| --- | --- |
| `file` | Path of the picture inside `assets.zip`, for example `pics/b1-1.jpg` |
| `media_id`, `sha256`, `bytes`, `content_type`, `width`, `height` | The stored file |
| `license`, `license_version`, `license_url` | The licence |
| `creator`, `creator_url` | Who made it |
| `title` | The picture's title at the provider |
| `source_url`, `foreign_landing_url` | The picture's page at the provider |
| `file_url` | Where the file was downloaded from |
| `attribution` | Text to credit the creator |
| `provider` | `openverse`, `pexels` or `pixabay` |
| `source_provider` | The original site behind an Openverse result, for example `flickr` |

Search ranking is not understanding. Keep queries specific (for example "rice grains macro", not "rice grain"), and review the pictures in a `gate:review` stage before they are used.
