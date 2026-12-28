# Catalogue review

For every published version, record evidence for each item before publishing.

- [ ] Read the exact pinned source and inspect each published file or wheel artifact.
- [ ] Justify every requested capability and data contribution.
- [ ] Confirm no secrets or secret-like literals are included.
- [ ] Set resource limits for executable packages and containers.
- [ ] Justify egress; use none unless the integration requires a named external service.
- [ ] Run the starter tests for the integration kinds in the release.
- [ ] Record artifact hashes and rebuild the files and wheels from pinned source.
- [ ] Document endpoint and credential references without their values.
- [ ] For a container, build and test the image and record its real digest.

For each entry and version, record: reviewer, review date, catalogue commit, pinned source commit and path, permission rationale, secret scan result, limits, egress rationale, tests, artifact hash or digest, and rebuild result.

The bundled examples (OpenAPI file, MCP file and native wheel) are signed with a development key for local testing. The thumbnail container is a draft without a published image.
