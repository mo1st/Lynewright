# Connect an assistant

Short help topics for people and assistants are in [help](help/); assistants
read them with the `help.get` tool and the dashboard shows them on its Help page.

Lynewright lets an AI assistant start production lines, follow their runs, and inspect review items. A line can stop at a human review gate. The assistant can decide that gate only when the line's **Who can decide reviews?** setting allows it.

## No command line needed

Once Lynewright runs and has an HTTPS address, everything on this page happens in a web page or in a chat. You connect the app once, sign in to Lynewright, and choose what the app may do. After that you write normal sentences, for example:

- "What is waiting for me in Lynewright?"
- "Start the page check and tell me the result."
- "Make a line that checks our status page every morning. Show it to me before you save it."
- "Why did the last run fail?"

You do not need to know names of tools, ids or JSON.

| App | Connect it | Use it | Limits set by the company |
|---|---|---|---|
| [Gemini](#gemini) | on the web | on the web and in the phone app | personal Google account, 18 or older, in the US, in English, with History on |
| [ChatGPT](#chatgpt) | on the web | on the web | Business, Enterprise and Edu plans |
| [Claude](#claude) | on the web | see the Claude guide | see the Claude guide |

These rules change often. The table was checked in December 2026; the linked help pages below are always newer.

## Before you connect

Deleting a production line through MCP uses `lines.delete` and the separate
`lines:delete` permission. Existing read-only or legacy full-access connections
do not gain it automatically. Lynewright requests a human decision through MCP
form elicitation or the project's linked Telegram reviewer, bound to the exact
line revision. Only project-owned lines can be deleted, and active runs block
deletion. Run history, managed files and installed integrations are preserved.
Deleting a line does not reset the installation.

Use a public HTTPS address for web assistants. The installer binds the dashboard to this machine by default. Put a TLS proxy or secure tunnel in front of Lynewright, set its public URL in the local settings, and make sure the OAuth callback returns to that same HTTPS origin. Do not expose the MCP service directly on an untrusted network.

In **Settings → Assistants**, create a project-scoped client and grant only the tools it needs. Lynewright shows its bearer token once with the `/mcp` connection URL. Copy the token into an MCP client that accepts bearer tokens; remove the client in Settings to revoke it. Web assistants normally use the browser sign-in flow instead, so you do not paste this token into them.

## Gemini

1. Open Gemini at [gemini.google.com](https://gemini.google.com/) and open **Settings → Connected Apps**. If it is not there, open **Personal Intelligence → Connected Apps**.
2. Under **Custom apps**, choose **Add a custom app**, enter your Lynewright HTTPS `/mcp` URL and continue.
3. Sign in to Lynewright when the OAuth page opens. Review the requested access and approve only the scopes you want to grant.
4. Write `@` in the chat, select the connected app and ask it to list your lines. Then ask it to start a line by name and provide the line's required inputs.
5. Follow the run with the assistant. When the run waits for review, open **Reviews** in Lynewright to inspect it. A line set to dashboard review cannot be approved through the assistant.

After this, the connected app also works in the Gemini phone app. Gemini asks you to confirm every action that changes something. For Google's rules on accounts, countries and languages, see its [custom app connection guide](https://support.google.com/gemini/answer/17209137).

## Claude

1. In Claude, open **Settings → Connectors** and choose **Add custom connector**.
2. Enter the Lynewright HTTPS `/mcp` URL and add the connector.
3. Connect it, sign in on the Lynewright OAuth page, and review the access request.
4. Enable the Lynewright tools you need from Claude's tools menu.
5. Ask Claude to list your lines, then start one with its required inputs. Use **Reviews** in Lynewright when a run reaches a dashboard-only review gate.

Anthropic currently offers remote custom connectors on eligible paid plans. See [Anthropic's custom remote MCP guide](https://support.anthropic.com/en/articles/11175166-about-custom-integrations-using-remote-mcp).

## ChatGPT

1. In a Business workspace, an administrator or owner does this. In Enterprise and Edu, an administrator can also allow other members.
2. Open [chatgpt.com/plugins](https://chatgpt.com/plugins), press the plus button and choose **Add custom MCP server**. In older workspaces it is under **Settings → Apps → Create**.
3. Enter a name and the Lynewright HTTPS `/mcp` address, choose OAuth, and finish the Lynewright sign-in and consent page.
4. Choose **Create as a plugin**, look at the tools it found, open a new chat and select it.
5. Ask it to list lines, then start one with its required inputs. Approve dashboard-only review gates from **Reviews** in Lynewright.

ChatGPT asks for confirmation before actions that change something, depending on the action and the settings of the workspace. Servers can be connected only on the web. See [OpenAI's current guide](https://help.openai.com/en/articles/12584461-developer-mode-and-full-mcp-connectors-in-chatgpt).

## Other MCP clients

1. Add a remote Streamable HTTP server using the Lynewright HTTPS `/mcp` URL.
2. Choose OAuth 2.1 and open the browser sign-in page. Review the account and requested scopes before approving.
3. If the client supports only bearer-token authentication, create a client in **Settings → Assistants** and paste its one-time token into the client's secure credential field. Give the client an end date (`expires_in_days`) when it is only needed for a while.
4. Call `lines.list`, inspect a line with `lines.get` (it names the inputs the line needs), and start it with `runs.start`. It answers at once with a `job_id` while the server does the work. Use `runs.get` to follow progress and `reviews.get` to inspect a waiting item.

## Apps and ideas

With the permissions for apps, an assistant can turn a sentence or a GitHub project into a running [app](apps.md):

| Tools | What they do |
|---|---|
| `ideas.*` | start from a sentence, answer the questions, read the proposal, accept it (needs a person) |
| `apps.*` | list apps and languages; add one from GitHub or from files; change its plan or files; build it (needs a person); start, stop, go back; read its log; send it a request (`apps.call`); use its tools; delete it (needs a person) |

`apps.call` reads at once. Every request other than `GET` or `HEAD`, and every one with content, first asks a person, who sees the app, the address and the content. The yes counts once and only for exactly that request.

An assistant can name a stored credential in a plan only when the person who connected it may do so: see [Credentials and workspaces](users-and-sign-in.md#credentials-and-workspaces).

For example: "Make a small page where customers can book a time. Show me the plan before you build it."

## How an assistant plans a line

Describe the outcome you want in ordinary language. The MCP connection provides
tool descriptions and workflow guidance; users do not need to supply tool names
or internal project IDs. The read-only `assistant.context` tool lists only the
connection's authorized active projects, its default project, and effective
permissions. When a project ID is omitted, project-scoped assistant tools use
the default project a workspace administrator chose
(`PUT /api/tenants/{tenant_id}/default-project`). When none is chosen, or it is
archived or outside the assistant's grant, the oldest authorized active project
is used. The reply names it in `default_project_used`. An explicit project ID is
still checked against both the assistant's grant and tenant ownership. Context
discovery requires `system:read`; it does not grant any new permissions.

Before saving a plan, assistants must call the read-only
`automation.preflight` tool with the complete proposal (objective, line name,
definition, and any constraints). It validates the actual line format and operation
arguments without creating a plan or running stages. Successful preflight returns
a short `receipt_ref` (`pfr_` and 32 hex characters) for an authenticated receipt
stored on the server, bound to the proposal, tenant, and calling client and valid
for ten minutes. `include: ["receipt"]` also returns the full `preflight_receipt`. MCP
`automation.plan` accepts exactly one of `receipt_ref` or `preflight_receipt`.
Either one can be used once. A failed save releases it so the call can be
repeated. Raw definitions and expired, used, or mismatched receipts are
rejected. The stored receipt is checked again against its tenant, client,
project, plan id, expected revision and definition hash. The service
rechecks project authorization and validation when saving. A receipt does not
approve the plan or authorize execution. The REST planning input is unchanged.

A blocked preflight returns structured issues and no receipt. The assistant
must explain the missing prerequisites rather than request plan approval or
silently remove parts of the requested workflow. Discovery excludes development
examples by default; `include_development_examples=true` is available only for
explicit inspection of fixtures. Operation discovery
preserves descriptions, asynchronous completion contracts and a `purpose` label;
bundled development examples are labelled `development_example`. Plans using
those examples are blocked unless explicitly marked as example workflows with
`constraints.allow_development_examples=true`. This flag must not be used to
substitute fixtures for a requested production capability.

For executor stages, preflight reads the installed executor's authenticated
capabilities operation and checks literal image digests and resource bounds
against live policy. A valid preflight is **not** proof of successful execution
or of the semantic correctness of arbitrary commands. Planning constraints
such as `max_repairs` remain metadata, not an implementation of a repair loop.

## Staying signed in, replacing a connection and changing its permissions

An assistant that signed in through the browser stays signed in while it is
used. **Settings > Limits** holds three values: the time without use (30 days),
the longest sign-in (180 days, however often it is used) and the seconds in
which a repeated renewal gets the same answer again (30; 0 turns this off). A
renewal repeated later than that counts as stolen and signs the assistant out.
A shorter limit applies at once, a longer one from the assistant's next use. A
sign-in that already ended must be connected again.

When an application connects again, the consent request lists your own earlier
connections. If you say that the new one replaces an old one, it keeps the old
one's identity, so its earlier drafts and plans stay visible, and the old
connection is revoked. Lynewright never suggests a match, because application
names are not verified.

An administrator can change what a connection may do without reconnecting it.
Removing a permission works on the next call. Adding one needs the dashboard
session of the person the connection works for. Every change is recorded with
the connection. No MCP tool can do this. `assistant.context` lists the
permissions a connection does not have, with the tools they would unlock.

## Changing a line without sending it back

A line can be 160 KiB, so an assistant sends only what changes. It reads the line with `lines.get`, then calls `automation.preflight`:

```json
{"objective": "A calmer tone", "base_line_id": "preview-…-39", "base_definition_sha256": "<from lines.get>",
 "edits": [{"path": "/stages/draft/args_template/context/rules", "old_text": "Write fast.", "new_text": "Write calmly."}]}
```

The server builds the complete new version, checks it, and answers with `changes` and a `receipt_ref` for `automation.plan`. The approval covers the complete result. To start from a saved plan instead, pass `plan_id`, `expected_revision` and `base_plan_hash`.

One edit is one of:

| Edit | Effect |
|---|---|
| `path`, `old_text`, `new_text` | replaces text that occurs exactly once at `path` |
| `path`, `value` | sets or adds a whole value; `/-` at the end of a list path adds to its end |
| `path`, `value`, `insert: "before"` or `"after"` | puts a new list item next to the one at `path` |
| `path`, `remove: true` | removes what is there |

A `path` is a JSON pointer in which a list item is named by its `id` (`/stages/draft/label`), or by its position when it has none. Inside a name write `~1` for `/` and `~0` for `~`. If one edit does not fit, nothing changes and the answer says what was found. `lines.compare` shows the difference between any two lines.

## Human approval in connected AI clients

For approval requests, Lynewright uses the standard MCP elicitation flow. A
client that advertises form elicitation receives the approval details and an
approve/reject choice inside its conversation. The AI's proposed choice is
ignored; Lynewright applies only the response returned by the client prompt.
This works with any MCP client that implements form elicitation, not only
Gemini. Each client controls how it obtains and renders the response, so
Lynewright cannot guarantee literal buttons or independently prove that a
client displayed the request to a person.

If a client does not support form elicitation, Lynewright sends the same
approval request to the active Telegram reviewer linked to that project. Some
clients advertise form elicitation but refuse every prompt by themselves. A
refusal faster than **Automatic refusal by an app** (5 seconds) is not counted
as a person's decision; the question goes to Telegram instead.

An administrator can choose where questions are asked: for the whole workspace,
for one project, or for one connected assistant. The choices are Automatic, In
the assistant's app, In Telegram, and Only in Telegram. With **Only in
Telegram** nothing but a tap in Telegram counts, and no assistant can choose
another way. Otherwise the assistant's choice applies to that one call
(`approval_channel`, normally `auto`), then the choice for the assistant, the
project and the workspace, in this order.

After the question was sent, the assistant can call `approvals.get` with the
`action_id` and `wait_seconds: 25`. It answers as soon as the person taps. Then
the assistant calls the same approval action again. `approvals.list` shows the
questions this assistant sent. Both only read, and only the assistant's own
requests.

An approval is bound to the tool, project, item revision or hash, and MCP
client. It has two separate times, both under **Settings**: 30 minutes to answer
and 60 minutes to use it after the tap. It is used once. If the action fails
before it did anything, the same approval can still be used; in every other
case the person is asked again, and the new message says what happened before.
After a refusal, the same request can be sent again after 10 minutes.
In-conversation elicitation requires the client to keep its Streamable HTTP
session open while the approval is displayed. If the MCP service is scaled to
multiple replicas, the proxy must keep that session on the same replica for
the duration of the request.

Plan approval requires the separately granted `automation:approve` scope. It
authorizes only creation of a disabled preview line; `automation:provision`
remains a separate permission to apply the authorized plan. Integration worker
approval requires `integrations:approve-deployment` in addition to the
deployment preparation scope. It queues the exact reviewed intent and issues
worker credentials, while leaving the integration disabled. These approval
scopes are opt-in and are not added to existing Full Access or restricted
clients automatically. Review decisions use `reviews:decide` and remain
limited by each line's review policy.

## Review control

New and existing lines default to **Dashboard only** review. In that mode an assistant can read the item and direct you to `/reviews`, but `reviews.decide` refuses approval or rejection. An administrator can set an individual line to **Dashboard or assistant** when assistant decisions are appropriate. For generic `gate:review` stages that must be decided in Telegram, set the line's `review_by` policy to `telegram` after connecting a bot and linking a reviewer in the same project. Lynewright sends approve/reject buttons and blocks dashboard and assistant decisions for those gates. A rejection through an AI client requires a reason. The run timeline records the MCP client and the Lynewright account that provisioned it.

Assistant clients can read lines, runs, and waiting reviews; start, cancel, or retry runs; and decide permitted reviews, subject to their grants. They cannot manage users or credentials.

## Correcting a finished result

An assistant can correct a result a person does not like, when its line allows it (see [Production lines](lines.md#correcting-a-finished-result)). The four tools need no ids that they have not shown themselves and look in every project of the connection. The connection needs only `runs:read` and `runs:start`.

| Tool | What it does |
| --- | --- |
| `corrections.open` (`run_id`, `picture`, `guide`, `part`) | Without `run_id`: the newest results that can be corrected. With it: a short guide, the file as lines with addresses and times, one picture sheet, and links to all sheets. |
| `corrections.words` (`run_id`, `search`) | Finds the names that are allowed in the file. |
| `corrections.change` (`run_id`, `changes`, `preview`, `again`) | Changes the file and starts the corrected version, or with `preview: true` only a check with new pictures. An empty list after a preview makes the full version. |
| `corrections.look` (`run_id`, `picture`) | Where it is, why a change was refused, the pictures of a preview, and the next call. |

The file is shown with one line per element, for example `beats.7 [0:21-0:24] {"kind":"act"} + steps (2) below`. Inner lists of objects follow as lines of their own (`beats.7.steps.0 {...}`), so that every place has an address that can be copied.

A change is one of these. All addresses mean the file as `corrections.open` showed it:

```json
{"at": "beats.7.text", "set": "New words"}
{"at": "beats.9", "remove": true}
{"at": "beats.4", "insert_after": [{"kind": "say", "text": "..."}]}
{"find": "old words", "replace": "new words"}
```

`insert_before` works like `insert_after`. `find` must fit one place unless `"all": true` is added, and ignores Arabic vowel marks when nothing fits exactly. If one change of the list is wrong, nothing is changed, and the answer says what is there instead.

Nothing is published by these tools. The corrected version asks for approval as usual, with "This is a corrected version" and what was changed in its first lines.

The links to pictures open in a browser without a login for one hour (`LYNEWRIGHT_CORRECTION_LINK_SECONDS`). An answer has at most 25,000 characters of text (`LYNEWRIGHT_CORRECTION_TEXT_MAX_CHARS`) and 140,000 characters with its picture (`LYNEWRIGHT_CORRECTION_ANSWER_MAX_CHARS`). A larger picture is made smaller or only linked.

## Making a new result

An assistant can make one more result of any kind the project has, such as a report or a video (see [Production lines](lines.md#making-a-new-result-on-request)). The connection needs only `runs:read` and `runs:start`.

| Tool | What it does |
| --- | --- |
| `creations.open` (`kind`, `search`, `example`) | Without `kind`: every kind that can be made, what each needs, and whether it asks before it publishes. With it: how to write one, a finished example and the values to choose. `search` finds prepared topics, `example` shows the file of one. |
| `creations.make` (`kind`, `file` or `topic` or `fields`, `preview`, `again`, `publish_without_approval`) | Starts it. A written file is first only checked and drawn. |

`corrections.words` takes a `kind` in place of `run_id`, so that names can be looked up before there is a run. After `creations.make` the assistant goes on with `corrections.look` (the pictures, or why the file was refused), `corrections.change` (repairs) and an empty list of changes (the full version). The full version then asks for approval as usual, with "This is a new result that was asked for" in its first line.

The same request is not started twice within a day unless `again: true` is sent. A prepared topic that was already shown to a person is refused in the same way.

## Controlled catalogue staging

With the explicit `integrations:install` permission, assistants can prepare and
request approval to stage exact signed catalogue wheels or container
declarations. `integrations.install` asks for the human decision in a compatible
MCP client or the linked Telegram reviewer before it stages the exact reviewed
request. Existing clients do not gain this permission automatically.
`integrations.search_catalogue` uses the discovery permission;
`integrations.prepare_install`, `integrations.install` and
`integrations.install_status` use the installation permission.

Staging leaves the integration disabled without grants. It does not install
arbitrary repositories, build or deploy a runtime, or make an operation ready.
Interrupted requests require administrator inspection and are never silently
replayed. See [controlled integration staging](architecture/controlled-integration-staging.md)
for the review flow, administrator API and current recovery limits.

## Repository discovery and API/MCP setup

Assistant connections with `integrations:discover` can search public GitHub
repository metadata and inspect a supplied repository URL. Inspection resolves
the default branch to a commit before reading files and records a pinned source
reference. Search results and repository inspection are evidence for a decision;
they do not establish that a project is safe, licensed for the intended use, or
compatible with the available runtime.

With `connections:request-setup`, an assistant can create and edit project-
scoped drafts for OpenAPI documents, already-running MCP endpoints, and
declarative integration files. A bounded read operation probe requires a human
decision in the connected MCP client or the linked Telegram reviewer. Enabling
a successfully probed draft requires a separate decision bound to its current
contents and installation summary. It grants network access, named credential
references when requested, and enables the declaration in the shared
integration registry.

Assistant OpenAPI probes accept only GET, HEAD and OPTIONS against a fixed inline
document. MCP probes require tools explicitly marked read-only and non-destructive.

Repository source code is not executed by these draft tools. A GitHub project
that exposes only a CLI can be inspected, but cannot yet be built, deployed, or
enabled through Lynewright. Use the signed catalogue path for supported
installations, or connect an already-running API/MCP service. These setup
permissions are explicit; existing assistant grants do not gain them silently.

## Managed software deployment

An enrolled worker can build and start an already staged signed adapter using a
fixed offline recipe. Assistants discover workers with `deployments.workers`,
request a preview with `deployments.prepare`, and read it with `deployments.get`.
The latter two tools require the separate `integrations:deploy` scope. Staging
requires `integrations:install`; existing OAuth grants do not silently acquire
either permission. Reconnect and review the additional scopes when needed.

An external AI client can request approval for the exact deployment when its
administrator grants `integrations:approve-deployment`; Lynewright asks for a
human decision in that client or sends it to the linked Telegram reviewer. This
approval queues deployment and issues worker credentials, while leaving the
integration disabled. Permission review and enabling remain separate. A loaded
runtime is not evidence that its operations function correctly; verify real
outputs before planning a production run. See the
[managed deployment runbook](architecture/managed-integration-deployment.md).

## Managed source installation

When configured, external assistants can discover source-worker capabilities,
prepare and request human approval for an offline Node/npm build, then separately
request private MCP hosting. Live protocol discovery creates a disabled setup
draft; the normal functional probe and integration approval remain required.
No end user needs to supply tool names or internal IDs.

This path is disabled by default in new installs. The isolated Linux checks cover
offline builds, private HTTP/stdio MCP, approved public HTTP access, companion
services and safe image release. External account credential references and
arbitrary build systems remain unsupported. See [the source worker runbook](architecture/managed-source-workers.md)
for supported projects, deployment preparation and exact readiness states.
