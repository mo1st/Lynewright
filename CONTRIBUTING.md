# Contributing to Lynewright

## Before you start

For anything larger than a small fix, open an issue first so we can agree on the approach. Keep a pull request to one change, add or update a test for it, and add a line under "Unreleased" in [CHANGELOG.md](CHANGELOG.md) when users will notice it. Participation follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Adding an integration

Start with the [integration how-to](docs/integrations-howto.md). It covers the five ways to add a tool: an OpenAPI document, an MCP server, a declarative YAML file, a CLI wrapper or a native Python package. An integration does not need to live in this repository. Examples for a CLI wrapper are in [templates/cli-wrapper/](templates/cli-wrapper/README.md), and the pytest helpers are in [testkit/](testkit/README.md).

## Interface and integration design

New screens and integration settings follow the [interface standard](docs/design-system.md).
Reuse the shared UI primitives, semantic tokens, and Settings section pattern.
Separate configuration, activity, approvals, and diagnostics. Include loading,
empty, error, saving, permission, keyboard, and responsive states in UI reviews.
Integrations use the host's existing configuration UI wherever possible.

## Development setup

Use Python 3.12+ and Node.js 22+. Clone the repository, create a virtual environment, then install the local packages and backend test dependencies from the repository root with `python -m pip install -e ./packages/execution-contracts -e ./integrations/workspace_tools -r backend/requirements-dev.txt`. Install dashboard dependencies from `frontend/` with `npm ci`. Docker Compose provides the local API and dashboard; copy `.env.example` to `.env` and use local-only credentials.

## Test commands

The tests import code from several top-level folders, so set `PYTHONPATH` to the repository root first (PowerShell shown; on Linux or macOS use `export PYTHONPATH=$PWD`). CI runs on Linux.

Backend and guards, from the repository root:

```powershell
$env:PYTHONPATH = (Get-Location).Path
Set-Location backend
python -m pytest app/tests
Set-Location ..
```

Dashboard, from `frontend/`:

```powershell
npm ci
npm run build
npm test
```

Testkit, from the repository root. It imports the backend's `app` package, so `PYTHONPATH` points at `backend/` here:

```powershell
python -m pip install -e ./testkit
$env:PYTHONPATH = (Resolve-Path backend).Path
python -m pytest testkit/tests
```

Catalogue tooling (run these commands from `catalogue/`):

```powershell
Set-Location catalogue
python -m pip install -r requirements-test.txt
python tools/verify.py
python -m pytest -q --ignore=sources
Set-Location ..
```

Template starters (all four, including Lynewright-marked tests):

```powershell
python -m pip install ./backend -e ./testkit
Push-Location templates/starters/openapi
python -m pip install -r requirements-test.txt
python -m pytest tests
Pop-Location
Push-Location templates/starters/mcp
python -m pip install -r requirements-test.txt
python -m pytest tests
Pop-Location
Push-Location templates/starters/native
python -m pip install -r requirements-test.txt
python -m pip install -e .
python -m pytest tests
Pop-Location
Push-Location templates/starters/cli-wrapper
python -m pip install -r requirements-test.txt
python -m pytest tests
Pop-Location
```

The root CI runs every starter test, including the `lynewright`-marked tests, after installing the backend and testkit from this repository.

Keep these guards green: `test_core_closure.py`, `test_docs_snippets.py`, the provenance guard, and the install-policy tests. The full backend suite includes them. Regenerate notices with `python tools/release/notices.py` and verify with `python tools/release/notices.py --check` after dependency changes.
## Contributions and sensitive data

Use [GitHub Issues](https://github.com/mo1st/Lynewright/issues) for bugs, feature requests, and questions, and pull requests for proposed changes. Report suspected vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

We use the Developer Certificate of Origin (DCO), not a Contributor Licence Agreement. Sign each commit with `git commit -s`. The sign-off must match the commit author. You can use your GitHub-provided noreply email address to keep your personal email private.

Never commit secrets, private hostnames, personal data, private keys, or temporary credentials. The project repository is [mo1st/Lynewright](https://github.com/mo1st/Lynewright).

## SPDX headers

For new source files that need a copyright/license notice, use `SPDX-License-Identifier: AGPL-3.0-or-later`. Do not mass-edit existing or generated files just to add headers.
