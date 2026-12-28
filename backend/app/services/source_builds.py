"""Scoped, exact-intent source builds dispatched only to enrolled workers."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
import uuid

from app.services.integration_install_policy import current_install_policy

from execution_contracts import NodeMcpBuildIntent, SourceBuildResult, SourceBuildWorkerCapabilities, SourceDerivationEvidence, canonical_json
from execution_contracts.source_build import assert_source_build_worker_compatible
from execution_contracts.node_recipe import RECIPE_SHA256, RECIPE_VERSION
from execution_contracts.source_inputs import SourceInputError, assert_build_memory_compatible, verify_build_inputs

from app.services.platform_services import (
    PlatformStore, MediaService, PlatformConflictError, PlatformNotFoundError,
    PlatformOperationError, PlatformValidationError,
)
from app.services.work_watch import pending_probe

# What a waiting claim is woken for; claim() itself still decides what is handed out.
# A worker that was disabled while it waits is woken too, so it is refused at once.
DISABLED_WORKERS = "SELECT id AS key,'disabled' AS token FROM deployment_workers WHERE enabled=0"
CLAIM_PROBE = pending_probe("SELECT worker_id AS key,id||':'||state AS token FROM integration_source_builds WHERE state IN ('queued','release_requested') ORDER BY id", DISABLED_WORKERS)


def source_build_policy() -> None:
    if os.getenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "") != "1":
        raise PlatformOperationError("Managed source builds are disabled; configure the enrolled source worker first.")
    if current_install_policy() == "catalogue-only":
        raise PlatformOperationError("The catalogue-only installation policy does not admit source builds.")


def source_worker_summary(db, tenant_id: str, worker_id: str) -> dict:
    base = {"source_build_ready": False, "source_build_status": "not_configured"}
    enrolled = db.execute("SELECT enabled FROM deployment_workers WHERE id=? AND tenant_id=?", (worker_id, tenant_id)).fetchone()
    if not enrolled or not enrolled["enabled"]:
        return base | {"source_build_status": "revoked"}
    if os.getenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED", "") != "1":
        return base | {"source_build_status": "disabled", "source_build_blocker": "Enable and configure the isolated source worker before requesting builds."}
    if current_install_policy() == "catalogue-only":
        return base | {"source_build_status": "policy_blocked", "source_build_blocker": "The installation policy only admits catalogue artifacts."}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_worker_capabilities'").fetchone():
        return base
    row = db.execute("SELECT report_json,received_at FROM source_worker_capabilities WHERE tenant_id=? AND worker_id=?", (tenant_id, worker_id)).fetchone()
    if not row or time.time() - row["received_at"] > 120:
        return base | {"source_build_status": "unavailable", "source_build_blocker": "No fresh capability report from the source worker."}
    try:
        caps = SourceBuildWorkerCapabilities.model_validate_json(row["report_json"])
    except ValueError:
        return base | {"source_build_status": "invalid_report"}
    from app.services.source_resource_limits import effective_build_caps
    caps = effective_build_caps(db, tenant_id, caps)
    ready = bool(caps.source_build_enabled and caps.rootless_podman and caps.cgroup_v2
                 and caps.offline_build_network and caps.enforceable_storage_quota and caps.toolchains
                 and RECIPE_SHA256 in caps.recipe_sha256_digests and RECIPE_VERSION in caps.recipe_versions
                 and caps.max_concurrent_builds > caps.active_builds and min(caps.max_cpu_millis, caps.max_memory_bytes,
                     caps.max_pids, caps.max_build_disk_bytes, caps.max_build_timeout_seconds) > 0)
    status='available' if ready else ('busy' if caps.active_builds else 'at_capacity' if not caps.source_build_enabled else 'unavailable')
    return base | {"source_build_ready": ready, "source_build_status": status,
                   "source_capabilities": caps.model_dump(mode="json")}


class SourceBuilds:
    def __init__(self, store: PlatformStore | None = None, *, tenant_id="ten_default"):
        source_build_policy()
        self.store = store or PlatformStore()
        self.tenant_id = tenant_id

    @staticmethod
    def schema(db):
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source_worker_capabilities(
            worker_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
            report_json TEXT NOT NULL, received_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS integration_source_builds(
            id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,
            client_id TEXT NOT NULL,draft_id TEXT NOT NULL,worker_id TEXT NOT NULL,
            intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,
            state TEXT NOT NULL,created_by TEXT NOT NULL,created_at REAL NOT NULL,
            expires_at REAL NOT NULL,lease_id TEXT,lease_until REAL,
            result_json TEXT NOT NULL DEFAULT '{}',error_code TEXT NOT NULL DEFAULT '');
        CREATE INDEX IF NOT EXISTS source_build_scope ON integration_source_builds(tenant_id,project_id,client_id,created_at);
        CREATE TABLE IF NOT EXISTS source_build_approvals(
            build_id TEXT PRIMARY KEY,intent_hash TEXT NOT NULL,approved_by TEXT NOT NULL,approved_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS source_build_releases(
            build_id TEXT PRIMARY KEY,requested_by TEXT NOT NULL,requested_at REAL NOT NULL,completed_at REAL);
        """)

    def _worker(self, db, identity):
        if identity.get("tenant_id") != self.tenant_id:
            raise PlatformNotFoundError("Worker is outside this tenant.")
        row = db.execute("SELECT id FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1",
                         (identity["id"], self.tenant_id)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Source worker is disabled or revoked.")

    def report_capabilities(self, identity: dict, report: dict) -> dict:
        caps = SourceBuildWorkerCapabilities.model_validate(report)
        if caps.worker_id != identity["id"] or abs(time.time() - caps.observed_at) > 60:
            raise PlatformValidationError("Source capability identity or observation time is invalid.")
        with self.store.connection() as db, db:
            self.schema(db)
            self._worker(db, identity)
            db.execute("INSERT INTO source_worker_capabilities VALUES(?,?,?,?) ON CONFLICT(worker_id) DO UPDATE SET report_json=excluded.report_json,received_at=excluded.received_at",
                       (caps.worker_id, self.tenant_id, canonical_json(caps), time.time()))
        return {"worker_id": caps.worker_id, "recorded": True}

    def capabilities(self, worker_id: str) -> SourceBuildWorkerCapabilities:
        with self.store.connection() as db:
            self.schema(db)
            self._worker(db, {"id": worker_id, "tenant_id": self.tenant_id})
            row = db.execute("SELECT report_json,received_at FROM source_worker_capabilities WHERE worker_id=? AND tenant_id=?",
                             (worker_id, self.tenant_id)).fetchone()
            if row is None or time.time() - row["received_at"] > 120:
                raise PlatformConflictError("No fresh source-build capabilities were reported by this worker.")
            from app.services.source_resource_limits import effective_build_caps
            return effective_build_caps(db, self.tenant_id, SourceBuildWorkerCapabilities.model_validate_json(row["report_json"]))

    def _row(self, db, build_id: str, *, project_id: str | None = None, client_id: str | None = None):
        row = db.execute("SELECT * FROM integration_source_builds WHERE id=? AND tenant_id=?",
                         (build_id, self.tenant_id)).fetchone()
        if row is None or (project_id is not None and row["project_id"] != project_id) or (client_id is not None and row["client_id"] != client_id):
            raise PlatformNotFoundError("Source build is unavailable to this connection. Builds are scoped to tenant, project and MCP client identity; reconnecting can change that identity. This does not establish that the record was deleted or its lease expired.")
        return dict(row)

    def get(self, build_id: str, *, project_id: str | None = None, client_id: str | None = None) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db, build_id, project_id=project_id, client_id=client_id)
        return {key: row[key] for key in ("id", "project_id", "draft_id", "worker_id", "state", "intent_hash", "created_at", "expires_at", "error_code")} | {
            "intent": json.loads(row["intent_json"]), "result": json.loads(row["result_json"]),
            "installed": False, "runtime_ready": False,
            "next_action": "Request human approval for this exact build hash." if row["state"] == "awaiting_approval" else
                           "Prepare a separate runtime deployment and verify the MCP protocol." if row["state"] == "built" else
                           "Read the build status; do not duplicate or replay uncertain work.",
        }

    def list(self,*,project_id,client_id):
        with self.store.connection() as db:
            self.schema(db)
            rows=db.execute('SELECT id,draft_id,worker_id,state,intent_hash,created_at FROM integration_source_builds WHERE tenant_id=? AND project_id=? AND client_id=? ORDER BY created_at DESC LIMIT 50',(self.tenant_id,project_id,client_id)).fetchall()
        return {'items':[dict(row) for row in rows],'project_id':project_id,
                'scope': 'current_mcp_client',
                'scope_note': 'Only this MCP client identity is listed. A reconnect can create a different identity; absent builds must not be described as deleted or cleaned up.'}

    def artifact_path(self, intent: NodeMcpBuildIntent, kind: str) -> Path:
        if kind not in {"source", "dependencies"}:
            raise PlatformNotFoundError("Unknown source build input.")
        media_id = intent.source.media_id if kind == "source" else intent.dependencies.media_id
        expected_bytes = intent.source.archive_bytes if kind == "source" else intent.dependencies.bundle_bytes
        expected_hash = intent.source.archive_sha256 if kind == "source" else intent.dependencies.bundle_sha256
        media = MediaService(self.store, tenant_id=self.tenant_id).get(media_id)
        metadata = media.get("metadata") or {}
        if media.get("project_id") != intent.project_id or metadata.get("sha256") != expected_hash:
            raise PlatformNotFoundError("Approved build input was not found in this project.")
        from app.services.integration_media_transfer import IntegrationMediaTransferService, managed_media_root
        root = managed_media_root()
        path = IntegrationMediaTransferService(temp_dir=root).resolve_managed_path(str(metadata.get("stored_as") or ""))
        if path.is_symlink() or not path.is_file() or path.stat().st_size != expected_bytes:
            raise PlatformConflictError("Approved source build input is missing or changed.")
        return path

    def _verify_derivation(self, derivation: SourceDerivationEvidence | None, project_id: str) -> None:
        if derivation is None:
            return
        from app.services.integration_drafts import retained_project_media_bytes
        media_service = MediaService(self.store, tenant_id=self.tenant_id)
        for media_id, digest, label in (
            (derivation.original_archive_media_id, derivation.original_archive_sha256, "original source archive"),
            (derivation.patch_media_id, derivation.patch_sha256, "source patch evidence"),
        ):
            media = media_service.get(media_id)
            details = media.get("metadata") if isinstance(media.get("metadata"), dict) else {}
            retained_project_media_bytes(
                self.store, self.tenant_id, project_id, media_id,
                expected_bytes=int(details.get("bytes") or details.get("size_bytes") or -1),
                expected_sha256=digest, label=label,
            )

    def _repair_integration_id(self, *, draft_id: str, project_id: str, client_id: str,
                               source_sha256: str, metadata: dict) -> str | None:
        if not metadata.get("source_derivation"):
            return None
        repair_integration_id = metadata.get("source_repair_integration_id")
        if repair_integration_id is not None:
            match = re.fullmatch(r"lynewright\.source\.([a-f0-9]{24})",
                                 repair_integration_id if isinstance(repair_integration_id, str) else "")
            if match is None:
                raise PlatformConflictError("Derived source no longer matches its workspace integration identity.")
            root_draft_id = "drf_" + match.group(1)
            with self.store.connection() as db:
                table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_workspaces'").fetchone()
                workspace = db.execute(
                    "SELECT 1 FROM source_workspaces WHERE tenant_id=? AND project_id=? AND client_id=? AND base_draft_id=?",
                    (self.tenant_id, project_id, client_id, root_draft_id),
                ).fetchone() if table else None
            if workspace is None:
                raise PlatformConflictError("Derived source no longer matches its workspace integration identity.")
            return repair_integration_id
        with self.store.connection() as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_workspaces'").fetchone()
            workspace = db.execute(
                "SELECT base_draft_id,client_id,current_archive_sha256 FROM source_workspaces "
                "WHERE tenant_id=? AND project_id=? AND current_draft_id=?",
                (self.tenant_id, project_id, draft_id),
            ).fetchone() if table else None
        if workspace is None:
            return None  # Legacy derived builds retain their original draft-scoped identity.
        root_draft_id = str(workspace["base_draft_id"])
        if re.fullmatch(r"drf_[a-f0-9]{24}", root_draft_id) is None:
            raise PlatformConflictError("The source workspace root draft identity is invalid.")
        expected = "lynewright.source." + root_draft_id.removeprefix("drf_")
        if workspace["client_id"] != client_id or workspace["current_archive_sha256"] != source_sha256:
            raise PlatformConflictError("Derived source no longer matches its workspace integration identity.")
        return expected

    def prepare(self, *, draft_id: str, worker_id: str, project_id: str, client_id: str, actor: str, options: dict) -> dict:
        from app.services.integration_drafts import IntegrationDraftStore
        allowed = {"entrypoint", "source_root", "build_script", "transport", "runtime_argv", "service_port", "mcp_path", "health_path",
                   "cpu_millis", "memory_bytes", "pids", "build_disk_bytes", "build_timeout_seconds"}
        if set(options) - allowed:
            raise PlatformValidationError("Source build options include unsupported fields.")
        with self.store.connection() as db:
            IntegrationDraftStore.ensure_schema(db)
            draft = db.execute("SELECT * FROM integration_drafts WHERE id=? AND tenant_id=? AND project_id=? AND status NOT IN ('discarded','enabled')",
                               (draft_id, self.tenant_id, project_id)).fetchone()
        if draft is None:
            raise PlatformNotFoundError("Source draft was not found in this project.")
        metadata = json.loads(draft["source_metadata_json"])
        archive = metadata.get("source_archive") or {}
        dependencies = metadata.get("dependency_bundle") or {}
        admission = metadata.get("node_source_admission") or {}
        target = dependencies.get("target_platform", "all")
        if target not in {"linux/amd64", "linux/arm64"}:
            raise PlatformConflictError("Acquire dependencies for an explicit worker platform before preparing a source build.")
        caps = self.capabilities(worker_id)
        options=dict(options)
        options.setdefault('memory_bytes',min(caps.max_memory_bytes,1_073_741_824))
        toolchain = next((value for value in caps.toolchains if value.target_platform == target), None)
        if toolchain is None:
            raise PlatformConflictError("No verified toolchain matches the retained dependency target.")
        source_root = options.get("source_root", ".")
        if admission.get("source_root") != source_root or dependencies.get("source_archive_sha256") != archive.get("sha256"):
            raise PlatformConflictError("Source root or dependency identity differs from inspected source.")
        raw_derivation = metadata.get("source_derivation")
        derivation = None
        integration_id = "lynewright.source." + draft_id.removeprefix("drf_")
        if raw_derivation is not None:
            try:
                derivation = SourceDerivationEvidence.model_validate(raw_derivation)
            except ValueError as exc:
                raise PlatformConflictError("Derived source evidence no longer matches the retained revision.") from exc
            if (derivation.derived_archive_sha256 != archive.get("sha256")
                    or derivation.derived_archive_media_id != archive.get("media_id")
                    or derivation.worker_id != worker_id or derivation.toolchain != toolchain):
                raise PlatformConflictError("Derived source evidence identifies different retained bytes.")
            self._verify_derivation(derivation, project_id)
            integration_id = self._repair_integration_id(
                draft_id=draft_id, project_id=project_id, client_id=client_id,
                source_sha256=str(archive.get("sha256") or ""), metadata=metadata,
            ) or integration_id
        script = str(options.get("build_script") or "")
        entrypoint = options.get("entrypoint")
        intent = NodeMcpBuildIntent.model_validate({
            **options, "build_script": script, "source_root": source_root,
            "build_id": "bld_" + uuid.uuid4().hex, "tenant_id": self.tenant_id, "project_id": project_id,
            "integration_id": integration_id, "worker_id": worker_id,
            "source": {"repository_url": "https://github.com/" + str(metadata.get("repository") or ""),
                       "commit": archive.get("commit"), "media_id": archive.get("media_id"),
                       "archive_sha256": archive.get("sha256"), "archive_bytes": archive.get("bytes")},
            **({"source_derivation": derivation.model_dump(mode="json")} if derivation else {}),
            "lockfile_sha256": admission.get("lockfile_sha256"), "lockfile_version": 3,
            "dependencies": {"media_id": dependencies.get("media_id"), "bundle_sha256": dependencies.get("sha256"),
                             "bundle_bytes": dependencies.get("bytes"), "lockfile_sha256": dependencies.get("lockfile_sha256"),
                             "manifest_sha256": dependencies.get("manifest_sha256"), "package_count": dependencies.get("package_count"),
                             "target_platform": target},
            "target_platform": target, "recipe_version": RECIPE_VERSION, "recipe_sha256": RECIPE_SHA256,
            "builder_image": toolchain.builder_image, "runtime_image": toolchain.runtime_image,
            "node_version": toolchain.node_version, "npm_version": toolchain.npm_version,
            "build_script_policy": "package_script" if script else "none",
            "runtime_argv": options.get("runtime_argv", ["node", entrypoint]),
        })
        assert_source_build_worker_compatible(intent, caps, now_epoch=int(time.time()))
        verified_inputs = verify_build_inputs(intent, self.artifact_path(intent, "source"), self.artifact_path(intent, "dependencies"))
        try:
            assert_build_memory_compatible(intent, verified_inputs)
        except SourceInputError as exc:
            raise PlatformValidationError(str(exc)) from exc
        encoded = canonical_json(intent)
        now = time.time()
        with self.store.connection() as db, db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE integration_source_builds SET state='cancelled',error_code='approval_expired' WHERE tenant_id=? AND state IN ('awaiting_approval','queued') AND expires_at<?", (self.tenant_id, now))
            # Repeated preparation does not create duplicate effects or discard a pending approval.
            rows = db.execute("SELECT id,intent_json FROM integration_source_builds WHERE tenant_id=? AND project_id=? AND client_id=? AND draft_id=? AND state IN ('awaiting_approval','queued','building')",
                              (self.tenant_id, project_id, client_id, draft_id)).fetchall()
            for row in rows:
                prior = json.loads(row["intent_json"])
                current = json.loads(encoded)
                prior.pop("build_id"); current.pop("build_id")
                if prior == current:
                    db.commit()
                    return self.get(row["id"], project_id=project_id, client_id=client_id)
                raise PlatformConflictError("This draft already has a different pending source build; inspect or cancel it first.")
            if db.execute("SELECT COUNT(*) FROM integration_source_builds WHERE tenant_id=? AND state='awaiting_approval'", (self.tenant_id,)).fetchone()[0] >= 16:
                raise PlatformConflictError("This tenant already has the maximum number of pending source build approvals.")
            db.execute("INSERT INTO integration_source_builds(id,tenant_id,project_id,client_id,draft_id,worker_id,intent_json,intent_hash,state,created_by,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,'awaiting_approval',?,?,?)",
                       (intent.build_id, self.tenant_id, project_id, client_id, draft_id, worker_id, encoded,
                        hashlib.sha256(encoded.encode()).hexdigest(), actor, now, now + 600))
        return self.get(intent.build_id, project_id=project_id, client_id=client_id)

    def _current(self, row: dict) -> NodeMcpBuildIntent:
        source_build_policy()
        intent = NodeMcpBuildIntent.model_validate_json(row["intent_json"])
        if hashlib.sha256(canonical_json(intent).encode()).hexdigest() != row["intent_hash"] or intent.recipe_sha256 != RECIPE_SHA256:
            raise PlatformConflictError("Source build intent or fixed recipe changed.")
        with self.store.connection() as db:
            project = db.execute("SELECT 1 FROM tenant_projects WHERE tenant_id=? AND project_id=? AND status='active'", (self.tenant_id, row["project_id"])).fetchone()
            if project is None:
                raise PlatformNotFoundError("The source build project is no longer active in this tenant.")
            draft = db.execute("SELECT source_metadata_json,status FROM integration_drafts WHERE id=? AND tenant_id=? AND project_id=?",
                               (row["draft_id"], self.tenant_id, row["project_id"])).fetchone()
        metadata = json.loads(draft["source_metadata_json"]) if draft else {}
        if not draft or draft["status"] in {"discarded", "enabled"} or (metadata.get("source_archive") or {}).get("sha256") != intent.source.archive_sha256:
            raise PlatformConflictError("The source draft changed or is no longer eligible for building.")
        stored_derivation = metadata.get("source_derivation")
        if (stored_derivation is None) != (intent.source_derivation is None):
            raise PlatformConflictError("Source derivation evidence changed after the build was prepared.")
        if intent.source_derivation:
            try:
                current_derivation = SourceDerivationEvidence.model_validate(stored_derivation)
            except ValueError as exc:
                raise PlatformConflictError("Retained source derivation evidence is invalid.") from exc
            if current_derivation != intent.source_derivation:
                raise PlatformConflictError("Source derivation evidence changed after the build was prepared.")
            self._verify_derivation(current_derivation, row["project_id"])
            expected_integration_id = self._repair_integration_id(
                draft_id=row["draft_id"], project_id=row["project_id"], client_id=row["client_id"],
                source_sha256=intent.source.archive_sha256, metadata=metadata,
            )
            if expected_integration_id:
                repair_integration_id = metadata.get("source_repair_integration_id")
                legacy_id = "lynewright.source." + row["draft_id"].removeprefix("drf_")
                if not ((repair_integration_id == expected_integration_id
                         and intent.integration_id == expected_integration_id)
                        or (repair_integration_id is None and intent.integration_id == legacy_id)):
                    raise PlatformConflictError("Derived source integration identity changed after build preparation.")
        assert_source_build_worker_compatible(intent, self.capabilities(intent.worker_id), now_epoch=int(time.time()))
        return intent

    def refresh_approval_window(self, build_id: str, *, intent_hash: str, project_id: str, client_id: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db,build_id,project_id=project_id,client_id=client_id)
        if row['state'] != 'awaiting_approval' or row['intent_hash'] != intent_hash:
            raise PlatformConflictError('Only an unchanged pending build can be reviewed again.')
        self._current(row)
        with self.store.connection() as db, db:
            changed = db.execute("UPDATE integration_source_builds SET expires_at=? WHERE tenant_id=? AND id=? AND client_id=? AND project_id=? AND state='awaiting_approval' AND intent_hash=?",
                (time.time()+600,self.tenant_id,build_id,client_id,project_id,intent_hash)).rowcount
            if changed != 1:
                raise PlatformConflictError('The build changed while renewing its review window.')
        return self.get(build_id,project_id=project_id,client_id=client_id)

    def approve(self, build_id: str, *, intent_hash: str, actor: str, project_id: str, client_id: str | None = None) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db, build_id, project_id=project_id, client_id=client_id)
        if row["intent_hash"] != intent_hash:
            raise PlatformConflictError("Source build hash differs from the reviewed intent.")
        with self.store.connection() as db:
            prior = db.execute("SELECT intent_hash FROM source_build_approvals WHERE build_id=?", (build_id,)).fetchone()
        if prior and prior["intent_hash"] == intent_hash and row["state"] in {"queued", "building", "built", "failed", "needs_attention"}:
            return self.get(build_id, project_id=project_id, client_id=client_id)
        self._current(row)
        with self.store.connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._row(db, build_id, project_id=project_id, client_id=client_id)
            if row["state"] != "awaiting_approval" or time.time() > row["expires_at"]:
                raise PlatformConflictError("Source build approval is expired or no longer pending.")
            if db.execute("SELECT 1 FROM integration_source_builds WHERE tenant_id=? AND worker_id=? AND state IN ('queued','building')", (self.tenant_id, row["worker_id"])).fetchone():
                raise PlatformConflictError("This source worker already has an active build.")
            db.execute("INSERT INTO source_build_approvals VALUES(?,?,?,?)", (build_id, intent_hash, actor, time.time()))
            db.execute("UPDATE integration_source_builds SET state='queued' WHERE id=?", (build_id,))
        return self.get(build_id, project_id=project_id, client_id=client_id)

    def claim(self, identity: dict) -> dict | None:
        with self.store.connection() as db:
            self.schema(db)
            self._worker(db, identity)
            now = time.time()
            # Look before writing: a claim with nothing to expire and nothing queued only reads.
            if db.execute("SELECT 1 FROM integration_source_builds WHERE worker_id=? AND state IN ('building','releasing') AND lease_until<? LIMIT 1", (identity["id"], now)).fetchone():
                db.execute("UPDATE integration_source_builds SET state='needs_attention',error_code='build_lease_expired' WHERE worker_id=? AND state IN ('building','releasing') AND lease_until<?", (identity["id"], now))
                db.commit()
            cleanup = db.execute("SELECT * FROM integration_source_builds WHERE tenant_id=? AND worker_id=? AND state='release_requested' ORDER BY created_at LIMIT 1", (self.tenant_id, identity['id'])).fetchone()
            if cleanup:
                lease_id = secrets.token_hex(24); until = time.time()+300
                changed = db.execute("UPDATE integration_source_builds SET state='releasing',lease_id=?,lease_until=? WHERE id=? AND state='release_requested'", (lease_id,until,cleanup['id'])).rowcount
                db.commit()
                if changed:return {'action':'release','intent':json.loads(cleanup['intent_json']),'intent_hash':cleanup['intent_hash'],'lease_id':lease_id,'lease_until':until}
            row = db.execute("SELECT * FROM integration_source_builds WHERE tenant_id=? AND worker_id=? AND state='queued' ORDER BY created_at LIMIT 1", (self.tenant_id, identity["id"])).fetchone()
        if row is None:
            return None
        row = dict(row)
        with self.store.connection() as db:
            approval = db.execute("SELECT intent_hash FROM source_build_approvals WHERE build_id=?", (row["id"],)).fetchone()
        if approval is None or approval["intent_hash"] != row["intent_hash"]:
            raise PlatformConflictError("No approval matches this queued build.")
        intent = self._current(row)
        if time.time() > row["expires_at"]:
            self.cancel(row["id"], project_id=row["project_id"], client_id=row["client_id"])
            return None
        lease_id = secrets.token_hex(24)
        until = time.time() + intent.build_timeout_seconds + 60
        with self.store.connection() as db, db:
            self._worker(db, identity)
            changed = db.execute("UPDATE integration_source_builds SET state='building',lease_id=?,lease_until=? WHERE id=? AND state='queued'", (lease_id, until, row["id"])).rowcount
        return {"intent": intent.model_dump(mode="json"), "intent_hash": row["intent_hash"], "lease_id": lease_id, "lease_until": until} if changed else None

    def lease(self, identity: dict, build_id: str, lease_id: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            self._worker(db, identity)
            row = self._row(db, build_id)
        if row["worker_id"] != identity["id"]:
            raise PlatformNotFoundError("Source build is not assigned to this worker.")
        if row["state"] != "building" or row["lease_id"] != lease_id or time.time() >= row["lease_until"]:
            raise PlatformConflictError("Source build lease is expired, cancelled or replaced.")
        return row

    def complete(self, identity: dict, build_id: str, *, lease_id: str, result: dict) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            self._worker(db, identity)
            row = self._row(db, build_id)
        if row["worker_id"] != identity["id"] or row["lease_id"] != lease_id:
            raise PlatformNotFoundError("Build result is outside this worker assignment.")
        intent = NodeMcpBuildIntent.model_validate_json(row["intent_json"])
        parsed = SourceBuildResult.model_validate(result)
        from app.services.integration_errors import redact_diagnostic
        from app.services.integration_file import IntegrationFileService
        excerpt = redact_diagnostic(IntegrationFileService.redact_untrusted_text(parsed.diagnostic_excerpt))
        parsed = parsed.model_copy(update={"diagnostic_excerpt": str(excerpt)[:12_000]})
        expected = {"build_id": build_id, "intent_sha256": row["intent_hash"], "builder_image": intent.builder_image,
                    "source_archive_sha256": intent.source.archive_sha256, "lockfile_sha256": intent.lockfile_sha256,
                    "dependency_bundle_sha256": intent.dependencies.bundle_sha256, "recipe_sha256": intent.recipe_sha256,
                    "target_platform": intent.target_platform,
                    "source_derivation_sha256": hashlib.sha256(canonical_json(intent.source_derivation).encode()).hexdigest() if intent.source_derivation else None}
        if any(getattr(parsed, key) != value for key, value in expected.items()) or parsed.completed_at > time.time() + 60:
            raise PlatformValidationError("Source build result does not match its approved inputs.")
        if row["state"] == parsed.status and row["result_json"] == canonical_json(parsed):
            return self.get(build_id)
        self.lease(identity, build_id, lease_id)
        with self.store.connection() as db, db:
            self._worker(db, identity)
            changed = db.execute("UPDATE integration_source_builds SET state=?,result_json=?,error_code=? WHERE id=? AND state='building' AND lease_id=? AND lease_until>?",
                                 (parsed.status, canonical_json(parsed), parsed.error_code, build_id, lease_id, time.time())).rowcount
            if not changed:
                raise PlatformConflictError("Source build changed before its result was committed.")
        return self.get(build_id)

    def cancel(self, build_id: str, *, project_id: str, client_id: str | None = None) -> dict:
        with self.store.connection() as db, db:
            self.schema(db)
            row = self._row(db, build_id, project_id=project_id, client_id=client_id)
            if row["state"] not in {"awaiting_approval", "queued", "building"}:
                raise PlatformConflictError("Only a pending source build can be cancelled.")
            db.execute("UPDATE integration_source_builds SET state='cancelled',lease_id=NULL,error_code='cancelled_by_owner' WHERE id=?", (build_id,))
        return self.get(build_id, project_id=project_id, client_id=client_id)

    def release(self, build_id, *, project_id, client_id=None, actor):
        with self.store.connection() as db, db:
            self.schema(db); db.execute('BEGIN IMMEDIATE')
            row=self._row(db,build_id,project_id=project_id,client_id=client_id)
            self._worker(db,{'id':row['worker_id'],'tenant_id':self.tenant_id})
            if row['state'] not in {'built','failed','needs_attention','cancelled'}:
                raise PlatformConflictError('Only an inactive source build can release its owned image.')
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_runtimes'").fetchone():
                if db.execute("SELECT 1 FROM source_runtimes WHERE build_id=? AND state NOT IN ('stopped','cancelled')",(build_id,)).fetchone():
                    raise PlatformConflictError('Stop every runtime for this build before releasing its image.')
            db.execute("INSERT INTO source_build_releases(build_id,requested_by,requested_at) VALUES(?,?,?) ON CONFLICT(build_id) DO NOTHING",(build_id,actor,time.time()))
            db.execute("UPDATE integration_source_builds SET state='release_requested',lease_id=NULL,error_code='' WHERE id=?",(build_id,))
        return self.get(build_id,project_id=project_id,client_id=client_id)

    def complete_release(self,identity,build_id,*,lease_id):
        with self.store.connection() as db, db:
            self.schema(db);self._worker(db,identity)
            row=self._row(db,build_id)
            if row['worker_id']!=identity['id'] or row['lease_id']!=lease_id or row['state'] not in {'releasing','released'} or (row['state']=='releasing' and row['lease_until']<time.time()):
                raise PlatformConflictError('Source image release assignment expired or was replaced.')
            db.execute("UPDATE integration_source_builds SET state='released' WHERE id=?",(build_id,))
            db.execute('UPDATE source_build_releases SET completed_at=COALESCE(completed_at,?) WHERE build_id=?',(time.time(),build_id))
        return {'released':True,'build_id':build_id}
