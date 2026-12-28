# Production packager

The bundled **Production packager** integration (`lynewright.integration.packager`, contract `lynewright.media.package`) bundles a line's artifacts into one zip. It never fails because a file is large.

## Operation `package_artifacts`

**Input:**

```text
{"artifacts": [ {artifact_id | media_id, sha256, bytes, label?, path?}, ... ], "name": "production-package.zip"}
```

- **Artifacts:** 1 to 32. Stage artifact objects such as `{{stages.render.output.artifacts.0}}` can be passed as they are; fields other than the listed ones are ignored.
- **Media:** every item must be managed media in the line's project.

**Behaviour:**

- **Copied into the zip:** files up to 20 MB each, and 60 MB in total. The smallest files go first, and each file's SHA-256 is checked before it is copied.
- **Listed, not copied:** larger files, such as a video or a big dataset. They appear in `manifest.json` with their media id, size, digest and the note "Kept as Lynewright managed media".
- **Manifest:** `manifest.json` in the zip lists every artifact in input order, with `stored: inline` (and its `path` in the zip) or `stored: referenced`.
- **Time budget:** 120 seconds.

**Output:**

| Field | Content |
| --- | --- |
| `artifacts[0]` | The zip: `artifact_id`, `media_id`, `sha256`, `bytes` |
| `items[]` | For a review stage |
| `files[]` | The paths inside the zip |
| `manifest` | The same entries as `manifest.json` |
| `inline_count` | How many files were copied |
| `referenced[]` | The files that were listed instead of copied |

This replaces the workspace-tools `package_artifacts` operation for production lines. That operation runs in a runner that reads at most 4 MB per file.
