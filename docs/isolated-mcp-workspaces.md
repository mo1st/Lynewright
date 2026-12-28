# Isolated MCP workspaces

`environments.create` creates a fresh tenant and default project using the existing
Lynewright tenancy boundary. It requires a separately consented `environments:create`
permission and an exact human approval through MCP elicitation or the current
project's linked Telegram reviewer. Legacy full-access grants do not include it.

Call it with `name` and optionally the current authorized `project_id` for routing
the approval. Only user-authorized OAuth connections are supported. Creation moves
the requesting OAuth application for that signed-in user, including renewed
consents, tokens and refreshes, to the new tenant. Other applications, other users
and the user's default workspace remain unchanged. The tool
does not mint credentials or expand the connection's existing permissions.

Each OAuth application/user pair can create one environment. Repeating the same name returns the existing
environment; a different name is rejected. Use a dedicated OAuth connection rather
than moving a connection that has unfinished work. There is no reset, deletion, or
switch-back operation. Revoke the dedicated connection when finished; the workspace
and its audit record remain available to its human owner in normal workspace access.

Renewed consent with exactly the same scopes reuses the live environment grant so
pending request identities remain valid. Changed scopes or a revoked grant never
inherit its permissions; the workspace binding still prevents fallback to the
original tenant.

After creation call `assistant.context` and discover actual operations, workers,
and setup readiness. No source workspace integrations, files, lines, credentials,
AI configuration, workers, or Telegram links are copied. Provisioning workers,
configuring AI, and linking approval channels remain separate setup tasks; this
tool does not claim they can all be performed through MCP.

`deployments.enroll_worker` can register a dedicated worker identity through MCP.
It requires `integrations:deploy`, a currently authorized OAuth workspace
owner/admin, and human approval of the exact project, worker name and digest-pinned
base image. It returns registration status only, never the worker credential.
Repeated calls for the same identity return the existing enrollment.

The new credential is encrypted and retained for a one-hour, one-time local
operator handoff through `IntegrationDeployments.consume_worker_bootstrap`.
That method is deliberately absent from HTTP and MCP. A trusted host operator
consumes it locally and starts the first-party deployment, source-build and
private-runtime agents using private directories and a fresh configuration file.
Do not print the handoff or put credentials in chat. No original worker token,
journal or runtime is copied. Enrollment alone does not grant shell access,
start software, or demonstrate worker readiness. Check `deployments.workers`
after startup; actual builds, deployments and tool enablement need their own
approvals. An expired or revoked bootstrap cannot be reused automatically.

This is application data isolation, **not a separate VPS or an execution sandbox**.
The application processes and database server are shared, as are server-wide
catalogue/bootstrap capabilities. Software still runs under the existing approved
deployment and network policies. A successful workspace creation alone does not
prove a clean installation or production pipeline works.
# Enabling a deployed signed package

Hosting approval does not grant package permissions. After `deployments.get` reports a healthy runtime,
call `deployments.prepare_enable` for the existing deployment. Review its tenant-wide manifest grants,
then call `deployments.enable` with the returned summary hash. A separate human decision and a live
OAuth workspace owner/admin are required. A revoked runner, replaced deployment, changed manifest,
changed catalogue trust, stale readiness, or changed approval summary blocks enablement.

Tenant runtime registries are shared within each process and recover enabled definitions from that
tenant's installed manifests after restart. They do not reuse another tenant's contributions or grants.

The host workflow worker selects due work across tenant queues, then claims, heartbeats and completes
each job through its tenant-scoped store. Ordinary queue callers remain tenant-scoped. Persisted actors
retain their tenant and project permissions; legacy queued actors recover only the job's recorded scope.
`assistant.context` reports secret-free AI configuration and per-project Telegram reviewer readiness;
configuration readiness does not prove a generation request or notification will succeed.

For code already bundled in the running host build, use `integrations.search_bundled`,
`integrations.prepare_bundled_enable`, and `integrations.enable_bundled`. The last step requires an
exact human approval and OAuth workspace owner/admin. It grants only that manifest's declared
permissions. It cannot load an arbitrary repository, enable a component absent from the host build,
or replace an existing integration with different provenance or a different manifest.

## Completed-run downloads and recovery

`runs.artifacts` requires both `runs:read` and `media:read`. It returns short-lived links only for
explicit managed-media references in a run from the connection's authorized project. Pass `stage_id`
to retrieve the final packaging stage without executing or packaging anything again.

An explicit identical retry can recover a completed generation result retained after a transport
timeout. Current SDK authorization is checked first. Recovery requires an identical SDK call hash,
integration, caller, project and provider arguments, plus an explicit idempotency key or a matching
durable production-line run/stage identity. Incomplete SDK calls are not treated as completed results.
Execution limits remain unchanged; a long initial generation can still time out and need reconciliation.

This path covers source builds and workspaces on shared infrastructure, not every repository or a
forced repair cycle. AI configuration is server-wide.

