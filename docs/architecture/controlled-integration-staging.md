# Controlled integration staging

## Scope and implementation status

This is the first installation slice: scope-bound previews and recorded staging
of **signed catalogue wheels and container declarations**. It reuses the existing
catalogue verifier, safe artifact downloader, wheel inspector and integration
registry. It contains no workflow-specific code.

Catalogue staging itself does not build images, pull containers, start services,
install host packages, grant capabilities, enable integrations or prove operational
readiness. Arbitrary Git repositories, source builds, locked dependency preparation
and isolated runtime deployment remain future work. Assistant connections can create project-scoped
OpenAPI/MCP setup drafts, request human approval for an exact operation probe, and
request separate approval to enable a successfully probed declarative integration.
This does not make source code executable. See the [assistant setup guide](../assistants.md)
for permission scopes and limits.

## Assistant flow

1. `operations.search` discovers real installed operations.
2. `integrations.search_catalogue` searches the cached, currently trusted signed
   catalogue. It does not search GitHub or the wider internet. At most 50 matching
   cards are returned. A candidate is not a working operation.
3. `integrations.prepare_install` records an exact version with catalogue serial,
   signing key, index hash, complete signed-entry hash and declared permissions.
   Its preview expires after ten minutes. Artifact permissions are catalogue
   declarations; wheel capabilities must match them before staging. The
   integration remains disabled without grants after staging. Package staging
   is refused when the host has enabled in-process package execution.
4. Review that preview, then pass its `request_id` and `summary_hash` to
   `integrations.install`. The service rechecks the currently trusted snapshot
   before downloading or registering. A changed index requires a new preview.
5. `integrations.install_status` reads the recorded outcome. `staged` means files
   staged or a container declaration registered; `ready_to_execute` stays false.
6. An administrator configures and deploys the isolated runtime using the existing
   runtime configuration facilities, reviews grants and verifies actual operations.
   Only real, ready operations can satisfy production preflight.

Discovery requires `integrations:discover`. Preview, staging and request status
require the **new explicit** `integrations:install` grant. Legacy full-access
clients do not inherit it. The consent screen and assistant settings describe
its workspace-wide effect. The request is bound to tenant, authorized project and
client; knowing another client's request ID is insufficient to access it.

The grant authorizes staging signed catalogue software across the tenant's
integration registry, not merely adding a project-local line stage. Request scope
limits who can access the request; it does not turn the shared registry or server
package directory into project-private storage.

## Durability and concurrency

The host database records the preview, who prepared/applied it, exact immutable
snapshot, timestamps and state. Admission atomically reserves the integration ID
and moves the request to `installing` before side effects. Package directories are
shared across tenants, so the reservation is global per integration ID. Existing
direct catalogue installs respect the same target reservation.

Repeated application of the same request returns its recorded state without
redispatch. An ordinary exception records `needs_attention` with a secret-free
exception category. A process interruption leaves `installing`; this is uncertain
work, not proof that a worker is still active. Neither state is automatically
replayed. Remote URLs, response headers and exception messages are not returned.

Claims for recorded requests remain reserved after success or failure. This
initial slice deliberately has **no automated claim release, uninstall/reinstall
or upgrade recovery**. An administrator must inspect the recorded request,
integration provenance, package integrity and any partial files before maintenance.
Direct installs normally release their temporary claim; a process crash can leave
that claim reserved too. Do not clear a claim while an installer may still be
running. Existing non-catalogue registry/import actions are not serialized by this
reservation, so concurrent administrative changes still require coordination.

There is no background installation queue or automatic runtime recovery worker.
The synchronous staging request uses the existing bounded downloader and wheel
limits. Durable records make uncertain effects visible and prevent blind replay;
they do not prove that an interrupted staging operation finished successfully.

## Administrator API

All endpoints require a tenant administrator:

- `POST /api/catalogue/installation-requests` with `project_id`, `integration_id`,
  and exact `version` prepares a preview.
- `GET /api/catalogue/installation-requests/{request_id}` reads a request in the
  administrator's tenant, including an assistant-created request.
- `POST /api/catalogue/installation-requests/{request_id}/apply` with
  `summary_hash` applies that reviewed request as the administrator.

Existing direct catalogue installation and repair endpoints remain available.
Wheel and container installation now captures entry and provenance attribution
from the same cache row, so a catalogue refresh during download cannot silently
change the recorded serial or signer for that installation.

## Remaining installation infrastructure

The next layer needs an enrolled deployment worker outside the API, pinned build
inputs and dependencies, resource/egress limits, durable deployment reconciliation,
credential references and a runtime readiness handshake. A separate discovery
layer can inspect public projects and propose adapters. Neither layer should run
arbitrary repository installation instructions on the API host.
