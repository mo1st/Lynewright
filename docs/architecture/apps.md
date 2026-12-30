# Apps

An **app** is a program that Lynewright sets up, builds and runs for you, in its own container. It can come from a GitHub repository, from a starter, or from files that an assistant wrote. A finished app can be opened in the browser, used as a tool in a line, or simply kept running.

This page is the design. The short guide for users is [Apps](../apps.md).

## The parts

| Part | Where | What it does |
|---|---|---|
| Contracts | `packages/execution-contracts/execution_contracts/apps.py` | The data that the server and the helper exchange |
| Languages | `backend/app/resources/app_recipes/*.yaml` | One file for each language. More can be added in the folder `LYNEWRIGHT_APP_RECIPES_DIR` |
| Setup | `backend/app/services/app_setup.py` | Looks at the files, finds the language and writes an `AppPlan` |
| Reading | `backend/app/services/app_reading.py` | Lets a second process read what strangers wrote: source code, API descriptions and help texts. It gets no secrets, and has 15 seconds and, on Linux, 1 GB of memory for each text. Only one text at a time may take longer than 5 seconds. The server goes on meanwhile |
| Wrappers | `backend/app/services/app_wrappers.py`, `apphelper/command_jobs.py` | Makes tools out of command-line programs and Python functions |
| Server | `backend/app/services/apps.py`, `backend/app/routers/apps.py` | Records apps, versions, approvals, orders, reports and calls |
| Assistant tools | `backend/app/services/app_tools.py` | `apps.*` and `ideas.*` for MCP clients |
| Helper | `apphelper/` | The only part that touches containers. It runs on Linux or WSL as an ordinary user with rootless Podman |
| Ideas | `backend/app/services/ideas.py`, `templates/apps/` | From a sentence to a line or an app |
| Dashboard | `frontend/src/pages/Apps.tsx`, `frontend/src/pages/Start.tsx` | |

The older path for npm MCP servers (`source_builds`, `source_runtimes`) stays as it is.

## Safety rules

They hold for every language and cannot be switched off by a repository, an assistant or a recipe.

1. **A person approves** the exact plan before the first build, and again when the plan or the source changes. The approval names the plan hash, the source hash, the commands and the computer. The question lists the files and the parts of the setup that differ from the starter or from what was found, and counts what does not fit. A yes to an idea is bound to the exact files of its proposal: other files that lie in the app are removed.
2. **Download without secrets, build without network.** `fetch` steps reach only `build_hosts`, through the allow-list proxy. `build` steps, where code of the project runs, have no network. System packages are installed in a layer that never sees the source. A container file of the project is read by the helper and written anew, one plain line for each instruction; the build tool never sees the original.
3. **Run with little.** No administrator, all capabilities dropped, no new privileges, a read-only root, fixed memory, processor, process and disk limits, no host folder and no container socket. Only the data folder and a temporary folder can be written.
4. **No internet unless listed.** A running app reaches only `hosts`, through the proxy. Private, loopback and link-local addresses are refused, also after a name was looked up.
5. **Apps do not see each other** or the server. Each has its own network.
6. **Secrets** are given at the start, by reference, and never appear in a plan or in an order that is stored. A known value is taken out of logs and out of the headers and content of answers of any size; an altered one (compressed, encoded, split) cannot be found. A plan may name a credential only as [Stored credentials](#stored-credentials) says.
7. **The helper proves its limits** with test containers when it starts. If one cannot be proven, it takes no work and says why.
8. **An app opens under its own host name**, so its pages cannot use the dashboard's sign-in. It is private by default: the dashboard hands out a short ticket. When this setting changes, or a person does not belong to the workspace any more, the open sign-ins end within a few minutes.

## Life of an app

`draft` → `waiting_for_approval` → `queued` → `building` → `starting` → `running` → `stopped`

It can also be `failed`, `unhealthy` or `waiting_to_restart`. Each approved change is a new **version**. The new version is built while the old one runs. It replaces the old one only after its health check passed; otherwise the old one goes on. The last versions are kept (`LYNEWRIGHT_APP_KEEP_VERSIONS`, 3) and one of them can be started again.

## Database

All tables have `tenant_id` and `project_id`.

- `apps`: `id, slug, name, about, source_kind (github|files|starter), source_ref, state, desired (running|stopped), current_version, helper_id, open_mode (private|public|closed), integration_id, created_by, created_at, updated_at`
- `app_versions`: `id, app_id, number, plan_json, plan_sha256, source_path, source_sha256, source_bytes, source_commit, commands_json, changed_json, credentials_for, approved_commands_json, image_id, state, approved_by, approved_at, error_code, error, log_tail, created_at`
- `app_orders`: `id, app_id, version_id, helper_id, action, state (queued|taken|done|failed), lease_id, lease_until, created_at`
- `app_calls`: `id, app_id, helper_id, state (queued|taken|done|expired), call_json, answer_json, body_path, answer_path, created_at, expires_at`
- `app_events`: `id, app_id, kind, detail_json, created_at`
- `app_helpers`: `helper_id, project_id, capabilities_json, received_at`. An empty `project_id` means every project of the workspace

`changed_json` holds what differs from the starter or from what was found. `credentials_for` is the computer that may receive the credentials of this version.

## Stored credentials

Credentials belong to the server, not to a workspace. An administrator of the server may name each of them in a plan. Everybody else may name only those that such an administrator allowed for the workspace (`platform_credential_workspaces`). This is checked when a plan names one, at the approval, at the start and again when the helper asks for the value. The answer is the same for a name that does not exist.

When an administrator of the server approves or starts a version, that version may have its credentials on that one computer. Others can then restart it there, but they cannot move it to a computer of their own. The rule is in `services/credential_access.py`, and connections of integrations use it too.

## Helper protocol

The helper calls the server; the server never calls the helper. It signs in with the token from its own enrolment (`Authorization: Bearer dwt_…`). The token of a deployment worker that was never enrolled for apps is refused. Plain HTTP is accepted only for a loopback address. Waiting requests use the existing long poll (`work_watch`).

| Request | Body | Answer |
|---|---|---|
| `POST /api/app-helper/v1/enrol` | `{"code"}`, without a sign-in | `{"token", "helper_id"}`. The code works once and for a short time |
| `POST /api/app-helper/v1/capabilities` | `AppHelperCapabilities` | `{"accepted": true}` |
| `POST /api/app-helper/v1/orders/claim` | `{"wait_seconds": n}` | `{"order": AppOrder \| null, "lease_id", "lease_until"}` |
| `POST /api/app-helper/v1/orders/{id}/lease` | `{"lease_id"}` | `{"active": bool, "lease_until"}` |
| `GET /api/app-helper/v1/orders/{id}/source` | header `X-App-Lease` | the source as `.tar.gz` |
| `POST /api/app-helper/v1/orders/{id}/secrets` | `{"lease_id"}` | `{"values": {NAME: value}}`, only for `start` and `restart` |
| `POST /api/app-helper/v1/reports` | `{"reports": [AppReport], "lease_id"?}` | `{"recorded": n}` |
| `POST /api/app-helper/v1/wanted` | `AppWantedRequest`: `{"visitors"?: [person]}` | `AppWantedAnswer`: `{"apps": [{"app_id", "version_id", "image_id", "plan_sha256", "desired", "slug", "keep_images", "open_mode"?}], "gone"?: [person]}`: the truth after a restart, and those of the visitors who may not open private apps any more |
| `POST /api/app-helper/v1/calls/claim` | `{"wait_seconds": n}` | `{"call": AppCall \| null, "lease_id"}` |
| `GET /api/app-helper/v1/calls/{id}/body` | header `X-App-Lease` | bytes, when `body_bytes` is larger than the inline part |
| `PUT /api/app-helper/v1/calls/{id}/answer-body` | header `X-App-Lease` | |
| `POST /api/app-helper/v1/calls/{id}/answer` | `{"lease_id", "answer": AppAnswer}` | `{"recorded": true}` |
| `POST /api/app-helper/v1/tickets/check` | `{"slug", "ticket"}` | `{"allowed": bool, "session_seconds": n, "app_id", "person"?}` |

The helper keeps an own small journal, so running apps go on when the server is away and come back after a restart of the computer. It starts a missing container again only for an app that `wanted` lists as running with the same image and plan.

## Dashboard API

Reading needs a signed-in member of the project; every change needs an administrator. All take `project_id`.

| Request | What it does |
|---|---|
| `GET /api/apps/languages` | Languages: `{id, name, notes}` |
| `GET /api/apps/helpers` | Helpers with `ready`, `problems` and what is in use |
| `POST /api/apps/helpers` | `{name, all_projects?}`. Enrols one and returns the one-line setup command, shown once. A server that knows its own commit names exactly that commit of the helper, otherwise `main` |
| `GET /api/apps`, `GET /api/apps/{id}` | List, and one app with its versions, plan and last log |
| `POST /api/apps` | `{name, about?, source: {kind: "github", url, ref?} \| {kind: "starter", id, answers?} \| {kind: "files", files: {path: text}}}`. Looks at the source and returns a draft with its plan, in plain words too (`explain`: list of sentences) |
| `PUT /api/apps/{id}/plan` | Changes the draft plan |
| `GET\|PUT /api/apps/{id}/files` | Reads or changes source files (`files` and `starter` apps, or a copy of a `github` app) |
| `POST /api/apps/{id}/approve` | `{version_id, plan_sha256, source_sha256, commands_sha256?, helper_id?}`. `commands_sha256` is needed when the version has commands already. `helper_id` is the `runs_on.id` that was shown, or empty when no computer was there. Refused with 409 when anything differs |
| `POST /api/apps/{id}/start\|stop\|restart` | |
| `POST /api/apps/{id}/rollback` | `{version_id}` |
| `DELETE /api/apps/{id}` | `{remove_data}` |
| `GET /api/apps/{id}/logs?lines=` | Fresh lines from the running program |
| `POST /api/apps/{id}/open` | `{url}` with a ticket |
| `POST /api/apps/{id}/connect` | Makes the app a tool: finds OpenAPI, MCP or the wrapper's description, creates the integration and returns `{integration_id, operations}`. Each operation still needs its usual approval |
| `GET /api/ideas/starters` | |
| `POST /api/ideas` | `{text}` → an idea with a proposal, or questions |
| `GET /api/ideas/{id}`, `POST /api/ideas/{id}/answer`, `POST /api/ideas/{id}/change`, `POST /api/ideas/{id}/accept` | See [Ideas](#ideas) |

## Assistant tools

`apps.languages`, `apps.list`, `apps.get`, `apps.create`, `apps.change_plan`, `apps.read_files`, `apps.write_files`, `apps.approve`, `apps.start`, `apps.stop`, `apps.restart`, `apps.rollback`, `apps.delete`, `apps.logs`, `apps.call`, `apps.connect`, `apps.open`, `ideas.start`, `ideas.get`, `ideas.answer`, `ideas.accept`.

`apps.approve`, `apps.delete` and `ideas.accept` need a human, through the approval that already exists. So does `apps.call`, except for `GET` and `HEAD` without content: the yes is bound to the app and its version, the method, the address and the hash of the content, and counts once. For a command app the question shows the whole line that the command starts, and says when it was changed after the version was approved. The assistant can never approve its own proposal.

With `LYNEWRIGHT_INSTALL_POLICY=catalogue-only` only starters can be built. Their answers and limits can be chosen, but a starter with changed files or another setup is refused at the change, the approval and the start.

## Calling an app from a line

An app that is connected is an ordinary integration. Its endpoint is `lynewright-app://<app_id>`. The HTTP adapter turns such a call into an `AppCall`, so OpenAPI, MCP and wrapper apps need no open port and work the same when the helper is on another machine. Long work uses the wrapper's or the API's own job and status pair, as `async_operation`.

## Command-line programs without a wrapper

Nothing is added to the program. After the build the helper runs it once with `help_words` and reports the text. The server turns the text into `AppCommand` entries: names, types, choices, files and defaults. A person can change them. They only choose words for the one approved program inside the same closed container, so each still needs the usual approval of an operation. But the right option can make a program print its credentials. When an assistant changes the commands of an approved version, or a person who may not give this version its credentials, they become a new version that waits for a yes. Until then the approved commands go on. When a command changes, its operation loses that approval and is not run until the app was connected and the operation approved again.

For each job the helper starts a fresh container of the approved image, gives it the input files, waits, takes the output files and removes it. To the server a command app looks like a small web API: `GET /openapi.json`, `POST /jobs/{command}` (multipart: `args` as JSON, and files), `GET /jobs/{id}` with `job_id, status, progress, outputs, error, artifacts`, `GET /jobs/{id}/files/{name}` and `DELETE /jobs/{id}`. The states and fields are those of the wrapper template, so lines use it as `async_operation`. For a Python library, the setup adds one small file that calls the chosen functions, and the library becomes a command app.

## Ideas

An idea is one sentence of a person: "I want customers to book a time, and I want to see the bookings". The answer is a **proposal** in plain words, with no code and no JSON:

```json
{
  "id": "idea_…", "state": "questions | proposal | building | ready | failed",
  "title": "Booking page",
  "summary": ["A page where customers choose a day and a time.", "A list of all bookings for you."],
  "questions": [{"id": "hours", "text": "Between which hours?", "example": "9 to 17"}],
  "makes": [{"kind": "app | line", "name": "…", "id": "…"}],
  "needs": [{"text": "An address of your mail service", "where": "/settings/credentials"}],
  "checks": [{"text": "The page opens", "passed": true}],
  "next": "answer | approve | open"
}
```

1. A configured AI provider, or the assistant in the chat, turns the sentence into a starter with answers, a line, or own files.
2. Lynewright checks the result itself: the plan, the line preflight, a build, a start, a health check and the checks that the proposal names. A failed build goes back once or twice with its log (`LYNEWRIGHT_IDEA_REPAIRS`, 2).
3. The person sees it running, asks for changes in their own words, and accepts.

Without an AI provider the starters are offered with a form, and a text to paste into a connected assistant.
