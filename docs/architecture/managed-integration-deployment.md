# Managed integration deployment

This optional infrastructure lets an assistant request installation of a signed
adapter, then request its deployment on an enrolled Linux worker. It contains no
production-line definitions or product-specific logic.

## Approval and execution

1. An operator provisions a non-root Linux account with rootless Podman, cgroup v2,
   Python and a preloaded runner image pinned by digest.
2. An administrator enrolls that worker through `POST /api/deployments/workers`.
   The returned credential is shown once and belongs only in the worker's private
   environment file. Enable `LYNEWRIGHT_DEPLOYMENTS_ENABLED=1` on API and MCP.
3. The assistant stages a verified signed catalogue wheel through the existing
   installation tools. Staging neither runs nor enables the package.
4. `deployments.workers` discovers enrolled workers. `deployments.prepare` creates
   an expiring preview bound to the staged installation, project, source snapshot,
   image, wheel bytes, normalized manifest, fixed build recipe and resource limits.
   The connection needs the explicit `integrations:deploy` permission.
5. An authenticated tenant administrator reviews the exact preview in Settings →
   Assistants → Software deployment. The approval API requires its exact hash.
   Assistants have no deployment-approval tool.
6. The worker installs the verified wheel using the fixed offline recipe. All
   dependencies must already be in the pinned base; repository build scripts and
   arbitrary Containerfiles are not accepted.
7. The runtime loads its declared implementation and reports its normalized
   manifest and contracts. Both that report and a recent worker observation are
   needed for `runtime_ready`. This does not prove functional operation.
8. Review integration capabilities and enable it separately. Verify actual outputs
   before using it in an automation plan.

## Worker configuration

Use `deployer/lynewright-deployer.service.example` with an operator-owned release
and virtual environment containing `packages/execution-contracts`. Required values:

```text
LYNEWRIGHT_DEPLOYER_API_URL=https://your-lynewright-origin
LYNEWRIGHT_DEPLOYER_TOKEN=<one-time enrolled credential>
LYNEWRIGHT_DEPLOYER_DATA_DIR=/short/private/runtime/path
LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES=registry.example/runner@sha256:<digest>
```

Protect the environment file as 0600 and runtime directory as 0700. The worker
validates socket-path length, account ownership, image allowlist and budgets.
Default policy permits four reservations, 1 GiB per runtime, 2 GiB combined,
two CPUs and 256 processes per runtime, with a 2 GiB free-disk floor. Override
`LYNEWRIGHT_DEPLOYER_MAX_*` budgets only as an operator. Failed or uncertain jobs
retain their reservations pending inspection.

Runtimes have no direct network, a read-only root, non-root UID, no Linux
capabilities, bounded processes/memory/CPU and temporary storage, no host database
or Podman socket, and no automatic restart. They see only a private directory
containing their runner-protocol socket. The host relay admits that runtime's
token and a narrow runner route set. No worker enrollment token enters a runtime.

## Scoped SDK

The runner supports configured AI generation, guarded public HTTP GET, managed
media reads and artifact uploads through the API. The API reconstructs the
original project-scoped caller and intersects its current permissions with the
integration's grants. Revoked clients or human memberships cannot keep using the
proxy. Provider credentials stay on the API side.

Read/generation calls have a durable per-invocation ledger. Identical successful
calls return the encrypted recorded result; uncertain or failed calls are not
automatically repeated. Calls and cached bytes have per-invocation limits. A
tenant-wide retention policy for this ledger remains future work.

## Reusable production adapter

`integrations/workspace_tools` is a separate installable adapter. Its contract is
`lynewright.tools.workspace`. It offers structured AI generation, text-file ZIP
bundles, public-page retrieval, Wikipedia encyclopedia search, real Chromium
desktop/mobile checks, file repair and artifact packaging. It uses the configured
AI provider and managed artifacts.

Wikipedia search is not general web/trend search. An assistant can supply URLs
from its own research, or another search integration can be installed. Browser
checks cover rendering, local resource failures, JavaScript errors, horizontal
overflow, titles, visible text and image alt attributes; they are not a complete
accessibility, security or visual-design audit. Bundles and media reads are bounded
to 4 MB compressed, with at most 32 files and 8 MB expanded.

Browser evidence uses the shared validation-report contract. The bounded
correction coordinator owns retry limits; the adapter does not add a second loop.

## Recovery and limits

The host journal checkpoints before effects. Container names and intent labels
make an interrupted create/start reconcilable. Restarting the worker rebinds the
same socket directory and retains the same runtime and credential. An exited or
missing runtime is marked for attention, never silently recreated.

Revoking a worker disables claims and its runner credentials. It does not remove
containers or images: an operator must inspect and stop the owned resources.
Automatic upgrades, target release, garbage collection, arbitrary repository
builds, direct egress policies and hard image-build disk quotas are not provided
by this slice. Rootless containers share the host kernel; use stronger isolation
for packages outside the operator's trust boundary.

## Verification

`tools/verification/vps_deployment_acceptance.py` exercises a disposable API and
actual rootless worker. Its development catalogue fixture is isolated from the
production database and never changes live catalogue trust. It checks approval,
actual package build and manifest readiness, managed file creation, Chromium
screenshots, ZIP packaging and controller restart without replacing the runtime.
Private acceptance credentials are not printed. Failed resources are retained
for inspection. A successful run stops its own test runtime and API container.
