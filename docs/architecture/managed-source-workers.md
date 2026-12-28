# Managed source builds and private MCP hosting

These workers cover offline builds, HTTP/stdio MCP calls, provisioned companion requests,
denied direct networking and owned-image release. Features remain disabled by default in new installs.
An accepted infrastructure lane does not mean a particular repository or workflow
has been installed or run.

## Scope

This is shared infrastructure. It contains no workflow stages, candidate repository
names or project-specific installation commands.

The first lane accepts a pinned public GitHub archive containing a single npm
package, a v3 lockfile, and a retained dependency bundle for the exact Linux
amd64 or arm64 worker platform. An operator supplies preloaded digest-pinned
builder and runtime images with matching Node versions. The builder also needs
Python 3.12+ and npm. Source code cannot select a host command or Dockerfile.

Unsupported: workspaces, alternative package managers or registries, dependency
install scripts, repository Dockerfiles, host application/engine mounts, direct
runtime networking, external credential references, server push and client sampling.
Companions require a public digest-pinned OCI image and a Python interpreter for
the finite relay; unlisted registries and unsupported layer formats are rejected.
Native dependencies requiring install scripts will fail rather than obtain
broader execution privileges. Retaining libc variants does not ensure they work
on the configured runtime image.

## External AI path

1. Discover installed operations and search/inspect missing public software.
2. Retain its pinned source archive and inspect the package and lockfile.
3. Discover `deployments.workers`. Acquire dependencies for the explicit worker
   platform; default `all` is evidence, not a usable build target.
4. `source_builds.prepare` binds source/dependency hashes, fixed recipe,
   toolchain tuple, platform, build script, entrypoint, transport and resources.
5. `source_builds.approve` requests an exact human decision using standard MCP
   elicitation or the existing Telegram fallback. A normal client's tool-call
   confirmation is not substituted for a server-bound human approval.
6. Use `source_builds.list` to resume in a fresh chat, and poll `source_builds.get`. `built` means the enrolled worker recorded an actual
   image ID and provenance hash; it does not mean installed or operational.
7. `integrations.inspect_image` resolves public OCI tags to exact digests and
   reports platform, entrypoint, size and format limits without loading layers.
   `source_runtimes.prepare` binds the built source image, optional companions,
   configuration, independent hosting limits and a public HTTP broker policy.
   `source_runtimes.approve` requests a separate exact human deployment approval.
8. Discover existing hosting with `source_runtimes.list`, poll `source_runtimes.get`, then `source_runtimes.discover` to check live MCP
   initialize/tool discovery. `running` alone is only container liveness.
9. `source_runtimes.create_draft` creates a deterministic declaration with every
   operation disabled. Use the existing draft validation, human-approved
   read-only functional probe and explicit enablement flow. No AI rewrites the
   manifest. A useful operation must succeed before functional readiness.
10. Discover the enabled operation through the normal operation registry before
    composing a workflow. Stop via `source_runtimes.stop` when needed.

The AI discovers and handles these steps internally. The end user supplies the
desired workflow and reviews concrete approvals, not internal IDs or commands.

## Build boundary and recovery

The controller authenticates with existing deployment-worker enrollment. A
separate source process and journal prevent source contracts from being confused
with signed catalogue deployments. Catalogue-only policy refuses this lane.
Source code gains no catalogue signature or additional capability grant.

Both API and worker verify source/dependency identities. The worker revalidates
the raw pinned lockfile and complete tarball bundle before execution. Source
archives and runtime tar output are inspected without host extraction, including
path traversal, links, entry types, metadata bounds and privileged mode bits.

The fixed recipe runs npm offline with install scripts disabled. Only the
explicitly reviewed package script can execute. Its rootless Podman container
has a read-only root, no network, capabilities dropped, no-new-privileges,
bounded CPU/memory/PIDs/time/logs, a measured tmpfs work quota and read-only input
mounts. Startup probes read real cgroup limits before capabilities are advertised.
Only a fixed validated runtime artifact is packaged using the operator image.

Build approval is append-only and digest-bound. Worker claims have a fenced
lease. Cancellation stops later input/control calls and kills an active command
on its next lease check. Recorded builds are never automatically executed again.
Interrupted builds become failed/uncertain; packaging can recover only a matching
owned image. Completion retries are idempotent for the same exact result.

The worker defaults to four retained build slots, including failures and uncertain
work. Stop every dependent runtime, then use `source_builds.release` to reclaim a
slot. The worker verifies ownership and removes an unused image without force or
prune. Source media, intent/provenance records and approvals remain retained.
Companion caches also collect only owned images without active assignments or
container references; operator-preloaded images are retained.

## Private MCP boundary

Runtime images execute rootless with `network=none`, no host ports, no engine
socket or application data mounts, a read-only root, resource limits and a bounded
temporary filesystem. Approved brokered hosting mounts only a worker-owned Unix
proxy socket and explicitly declared read-only service configuration files. Hosting
approval cannot enable integration operations implicitly.

For stdio servers a fixed Node bridge owns at most eight sessions/children and
supports finite JSON-RPC requests. Child stderr is discarded and responses are
bounded. HTTP servers use their approved entrypoint directly. Both are reached
through a worker-owned, finite loopback relay inside the container.

The API accepts only a `managed-source://srt_…` identity bound to the approved
tenant, active project, integration, worker and image. It cannot select an
internal host/port or bypass the public HTTP URL policy. Each request is queued
once, claim-fenced, expires after 20 seconds and is never replayed on uncertainty.
Payloads are cleared after claim; replies are bounded and deleted after read.
An expired/stopped/revoked worker cannot forward further MCP calls.

The public broker resolves and pins DNS addresses, refuses private/link-local/
transition addresses, and permits HTTP port 80 or HTTPS CONNECT port 443 only for
approved hosts. Named companion origins use a finite HTTP relay inside their
owned containers. They do not create arbitrary internal-network exemptions.

Companion acquisition is anonymous and limited to admitted public registries.
Manifest/config/layer hashes, platform and compressed/expanded size bounds are
verified before a local-directory import. No repository Dockerfile runs. The
controller has separate systemd memory/CPU/task limits as well as per-container
limits. Configuration can use `${managed_proxy_url}` or a locally generated
`${managed_random_secret}`. External account credential injection is not supported.

The SDK still enforces normal integration permissions and approved tool lists.
Managed connections cannot move projects, inject credential references or change
their approved runtime endpoint. Functional probes additionally require live
read-only and non-destructive annotations.

The runtime journal commits before container creation. After a controller restart
it only inspects the owned container and exact image; it does not replay starts.
Missing/exited containers require attention. Worker revocation blocks requests
immediately; an authenticated revocation response makes the worker remove only
its owned runtime containers.

## Operator setup before acceptance

- Keep `LYNEWRIGHT_SOURCE_BUILDS_ENABLED`, `LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED`
  and `LYNEWRIGHT_SOURCE_BROKER_ENABLED` disabled until the isolated host is prepared.
- Use a non-root Linux account with rootless Podman, delegated cgroup v2 limits
  and enough disk/RAM for the configured ceilings alongside existing services.
- Install the release's `packages/execution-contracts` into the worker's Python
  3.12+ environment. Set the release directory as its working directory.
- Build an operator-owned toolchain using `deployer/Containerfile.source-toolchain`
  and an approved digest-pinned Debian Node base. The toolchain build is operator
  setup, separate from executing an untrusted source build. Record/preload its
  digest; a mutable tag or a bare local image ID is not an approved image reference.
- Copy `deployer/source-worker.env.example` into an owner-only environment file.
  Configure enrollment, private state paths and builder/runtime image digests.
  The runtime's total memory budget defaults to 1 GiB, independent of the builder.
  These env limits are starting defaults. See "Resource limits" below.
- Configure the two example user systemd services for the release and Python
  paths. They have separate journals/locks and can share an enrollment identity
  with the existing catalogue worker. They do not replace that worker.
- Enable deployments and the selected source/broker flags consistently on API/MCP and any
  separate workflow execution worker; keep installation policy identical across
  those processes. Start the
  workers, and inspect fresh capabilities. A source worker must report its actual
  fixed recipe and exact toolchain tuple before requests can be approved.

## Resource limits

Each worker advertises two values per limit:

- **Ceiling (`max_*`)**: what the worker itself enforces. It is derived from host memory minus
  `LYNEWRIGHT_SOURCE_HOST_RESERVED_MEMORY_BYTES` (default 3 GiB), the host CPU count and free
  disk minus 10 GB of headroom (companion images only), capped by protocol maxima (8 GiB and
  8 CPU per container, 16 GiB total, 8 GiB companion images, 10 GB build workspace, 1 hour
  build time). The build workspace is a tmpfs, so its ceiling follows spare RAM, not disk. A ceiling is
  never lower than the configured default, so nothing that worked before is refused.
- **Default (`default_*`)**: the starting value from the worker env file.

An administrator chooses the effective value between the minimum and the ceiling in
**Settings > Resource limits** (`GET/PUT /api/settings/resource-limits`). Admission uses the
effective value, and `deployments.workers` reports it as `max_*` to assistants. Changes apply
to new builds and runtimes immediately; nothing running is stopped. These endpoints are
admin-dashboard only. MCP clients and the internal operator cannot change them, so an AI
connection cannot raise its own resources.

Deploy the API first, then the worker. Older APIs reject the new capability fields, while
the new API treats an older worker's `max_*` values as both default and ceiling.

## Acceptance and repository-specific readiness

Before enabling this on a server, exercise an actual offline build and finite HTTP
and stdio MCP calls on Linux. Verify cancellation, restart recovery, resource
limits, approval/scoping failures, stale/revoked workers and existing catalogue
deployment regressions. Record the checks and exact release hashes in the rollout record. A synthetic
fixture acceptance does not attest a third-party project or its configuration.

`mcp-searxng` requires a separate SearXNG service. An assistant must discover and
inspect its upstream image and configuration, declare a compatible companion and
its public-host policy, then verify a real search after approval. This infrastructure
change does not install that project. A successful `tools/list`
is not evidence of useful search.

Protocol annotations describe declared behavior; they do not replace sandboxing
or human approval. MCP read-only annotations do not require a redundant destructive
hint, while explicit contradictory hints remain refused for probes.

Primary references: [Podman networking](https://docs.podman.io/en/latest/markdown/podman-create.1.html),
[public OCI authentication](https://distribution.github.io/distribution/spec/auth/token/),
[SearXNG proxy configuration](https://docs.searxng.org/admin/installation-searxng),
and [MCP tool annotation semantics](https://ts.sdk.modelcontextprotocol.io/v2/api/%40modelcontextprotocol/server/server/mcp.html).
