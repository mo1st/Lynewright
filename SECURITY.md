# Security policy

Lynewright is an early release. Security reports are handled on a best-effort basis; there is no guaranteed response time.

## Private reporting

Report suspected security vulnerabilities through [GitHub's private vulnerability reporting form](https://github.com/mo1st/Lynewright/security/advisories/new). Do not include exploitable details, credentials, or personal data in public issues. If the private reporting form is unavailable, open a [GitHub issue](https://github.com/mo1st/Lynewright/issues/new) requesting that private reporting be enabled, without describing the vulnerability.

Use [GitHub Issues](https://github.com/mo1st/Lynewright/issues) for ordinary bugs, feature requests, and general questions. No personal email contact is required.

## Scope

Include the version or commit, how to reproduce the problem, and what an attacker gains. Fixes are made on `main`; older commits are not patched separately.

Reports are in scope when they affect:

- authentication, sessions, tokens or OAuth;
- the permissions of MCP and API clients, and the human approval steps;
- the server reader, its allow-list and redaction of secrets;
- the SSRF guard and internal endpoint references;
- runner, executor, build and deployment isolation;
- catalogue signatures and the development-key gate, installation policy and the confirmation gate;
- managed-media links and artifact transfers.

The security of user-written integration code itself is out of scope. Native packages are trusted code and must be reviewed before installation; the runner is a containment boundary, not a guarantee that arbitrary code is harmless.

## Bundled development catalogue

The bundled catalogue is a development example, signed with a development key and containing placeholder artifact URLs under `catalogue.example.invalid`. It is not a hosted production catalogue. The `backend/app/resources/catalogue-release-key.pub` file is intentionally empty; this release provides no built-in production signing key.

For production, host a catalogue with real artifact URLs, sign its index with your own private key, and configure `LYNEWRIGHT_CATALOGUE_URL` and `LYNEWRIGHT_CATALOGUE_KEYS` with its URL and trusted public key. Keep the private key offline and outside the repository and server. Never enable `LYNEWRIGHT_CATALOGUE_ALLOW_DEV_KEY` in production. See the [catalogue guide](docs/integrations/catalogue.md).
