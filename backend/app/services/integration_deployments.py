"""Owner-approved, durable deployment requests for enrolled isolated workers."""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
import os
import re
import secrets
import time
import uuid
from pathlib import Path
from typing import Any

from execution_contracts import DeploymentIntent, canonical_json
from app.config import get_settings

from app.services.catalogue import CatalogueService
from app.services.catalogue_installation import _package_directory
from app.services.integration_install_requests import IntegrationInstallRequests
from app.services.integration_provenance import get_provenance
from app.services.integration_registry import IntegrationRegistry
from app.services.integration_runner import IntegrationRunnerService
from app.services.platform_services import PlatformStore, PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformValidationError
from app.services.secret_store import encrypt_secret, decrypt_secret
from app.services.work_watch import pending_probe

# What a waiting claim is woken for; claim() itself still decides what is handed out.
# A worker that was disabled while it waits is woken too, so it is refused at once.
DISABLED_WORKERS = "SELECT id AS key,'disabled' AS token FROM deployment_workers WHERE enabled=0"
CLAIM_PROBE = pending_probe("SELECT worker_id AS key,id||':'||state AS token FROM integration_deployments WHERE state IN ('queued','deploying') ORDER BY id", DISABLED_WORKERS)


def manifest_hash(manifest: dict) -> str:
    from app.services.extension_manifest import ExtensionManifest
    normalized=ExtensionManifest.model_validate(manifest).model_dump(mode="json")
    return hashlib.sha256(canonical_json(normalized).encode()).hexdigest()


def _id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex


class IntegrationDeployments:
    """No subprocess/container access. Secrets leave only via enrolled worker auth."""
    def __init__(self, store: PlatformStore | None = None, *, tenant_id: str = "ten_default"):
        if os.getenv("LYNEWRIGHT_DEPLOYMENTS_ENABLED", "").strip() != "1":
            raise PlatformOperationError("Managed deployments are disabled; enroll and configure the isolated worker first.")
        self.store = store or PlatformStore()
        self.tenant_id = tenant_id

    def revoke_worker(self, worker_id: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            IntegrationRunnerService.ensure_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                if not db.execute("SELECT 1 FROM deployment_workers WHERE id=? AND tenant_id=?", (worker_id,self.tenant_id)).fetchone():
                    raise PlatformNotFoundError("Worker not found.")
                db.execute("UPDATE deployment_workers SET enabled=0 WHERE id=? AND tenant_id=?", (worker_id,self.tenant_id))
                db.execute("UPDATE integration_runner_tokens SET revoked_at=? WHERE id IN (SELECT runner_id FROM integration_deployments WHERE worker_id=? AND tenant_id=?)",
                           (datetime.now(UTC).isoformat(),worker_id,self.tenant_id))
                db.execute("UPDATE integration_deployments SET state='needs_attention',error_code='worker_revoked' WHERE worker_id=? AND tenant_id=? AND state IN ('queued','deploying','awaiting_readiness','ready')", (worker_id,self.tenant_id))
                for table in ("integration_source_builds", "source_runtimes"):
                    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                        if table == "source_runtimes":
                            from app.services.source_runtimes import SourceRuntimes
                            SourceRuntimes.schema(db)
                            db.execute("UPDATE source_runtimes SET state='needs_attention',error_code='worker_revoked' WHERE worker_id=? AND tenant_id=? AND state NOT IN ('built','failed','cancelled','stopped')", (worker_id, self.tenant_id))
                        else:
                            db.execute(f"UPDATE {table} SET state='needs_attention',error_code='worker_revoked' WHERE worker_id=? AND tenant_id=? AND state NOT IN ('built','failed','cancelled','stopped')", (worker_id, self.tenant_id))
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='app_helpers'").fetchone():
                    from app.services.apps_helpers import let_go
                    let_go(db, worker_id)
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return {"worker_id": worker_id, "revoked": True, "runtime_cleanup": "Required on the deployment host; revocation blocks further runner API access."}

    @staticmethod
    def schema(db):
        db.executescript("""
            CREATE TABLE IF NOT EXISTS deployment_workers (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, name TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE, base_image TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, last_seen REAL
            );
            CREATE TABLE IF NOT EXISTS integration_deployments (
                id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
                client_id TEXT NOT NULL, installation_id TEXT NOT NULL, integration_id TEXT NOT NULL,
                worker_id TEXT NOT NULL, intent_json TEXT NOT NULL, intent_hash TEXT NOT NULL,
                snapshot_json TEXT NOT NULL, state TEXT NOT NULL, created_by TEXT NOT NULL,
                created_at REAL NOT NULL, expires_at REAL NOT NULL,
                approved_by TEXT, approved_at REAL, dispatch_until REAL,
                runner_id TEXT, runner_secret TEXT, image_id TEXT,
                observed_at REAL, ready_manifest TEXT, ready_at REAL, error_code TEXT
            );
            CREATE TABLE IF NOT EXISTS deployment_approvals (
                deployment_id TEXT PRIMARY KEY, intent_hash TEXT NOT NULL,
                approved_by TEXT NOT NULL, approved_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS deployment_targets (
                tenant_id TEXT NOT NULL, integration_id TEXT NOT NULL, deployment_id TEXT NOT NULL,
                PRIMARY KEY(tenant_id,integration_id)
            );
            CREATE TABLE IF NOT EXISTS deployment_worker_supervisor_bindings (
                source_tenant_id TEXT NOT NULL, source_worker_id TEXT NOT NULL,
                target_tenant_id TEXT NOT NULL, target_project_id TEXT NOT NULL,
                target_worker_id TEXT NOT NULL UNIQUE, approved_by TEXT NOT NULL, created_at REAL NOT NULL,
                PRIMARY KEY(target_tenant_id,target_project_id)
            );
        """)

    def enroll(self, *, name: str, base_image: str, bootstrap_actor=None, project_id: str = "") -> dict:
        from execution_contracts.deployment import IMAGE_PATTERN
        if not isinstance(name,str) or name != name.strip() or not 1 <= len(name) <= 100 or any(ord(c)<32 for c in name):
            raise PlatformValidationError("Worker name must contain 1 to 100 printable characters.")
        if not re.fullmatch(IMAGE_PATTERN, base_image) or len(base_image) > 2048:
            raise PlatformValidationError("Worker base image must be a fully qualified digest-pinned runner image.")
        token = "dwt_" + secrets.token_urlsafe(40)
        worker_id = _id("dw_")
        with self.store.connection() as db:
            self.schema(db)
            self.bootstrap_schema(db)
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            try:
                if bootstrap_actor is not None:
                    from app.services.mcp_environments import oauth_owner_grant, bound_tenant
                    from app.services.mcp_human_approval import current_human_approval
                    grant = oauth_owner_grant(db,bootstrap_actor,'integrations:deploy')
                    if bootstrap_actor.tenant_id != self.tenant_id or bound_tenant(db,grant['grant_id'],grant['admin_user_id']) not in {None,self.tenant_id}:
                        raise PlatformOperationError('Worker enrollment is outside this OAuth workspace.')
                    if project_id not in bootstrap_actor.project_ids or not db.execute("SELECT 1 FROM tenant_projects WHERE tenant_id=? AND project_id=? AND status='active'",(self.tenant_id,project_id)).fetchone():
                        raise PlatformNotFoundError('Worker project is not authorized.')
                    approval = current_human_approval() or {}
                    subject = approval.get('approval_subject') if isinstance(approval.get('approval_subject'), dict) else {}
                    if any(subject.get(key) != value for key, value in {'name':name,'base_image':base_image,'project_id':project_id}.items()) or approval.get('decision') != 'approve' or approval.get('approval_project_id') != project_id:
                        raise PlatformOperationError('Worker enrollment requires approval for this exact identity and image.')
                    has_clean_environments = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='mcp_clean_environments'").fetchone()
                    environment = db.execute("SELECT source_tenant_id FROM mcp_clean_environments WHERE tenant_id=? AND project_id=?", (self.tenant_id, project_id)).fetchone() if has_clean_environments else None
                    supervisor = subject.get('supervisor')
                    if environment is not None:
                        if not isinstance(supervisor, dict) or supervisor.get('target_tenant_id') != self.tenant_id or supervisor.get('target_project_id') != project_id or supervisor.get('source_tenant_id') != environment['source_tenant_id']:
                            raise PlatformOperationError('Clean-workspace worker enrollment requires its exact approved parent supervisor binding.')
                        if not db.execute("SELECT 1 FROM tenant_memberships m JOIN tenants t ON t.id=m.tenant_id WHERE m.tenant_id=? AND m.user_id=? AND m.is_active=1 AND m.role IN ('owner','admin') AND t.status='active'", (environment['source_tenant_id'], grant['admin_user_id'])).fetchone():
                            raise PlatformOperationError('The clean-workspace owner is no longer an administrator of its recorded source workspace.')
                        source_worker = db.execute("SELECT 1 FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1", (supervisor.get('source_worker_id'), environment['source_tenant_id'])).fetchone()
                        if source_worker is None or not db.execute("SELECT 1 FROM tenant_projects WHERE project_id=? AND tenant_id=? AND status='active'", (supervisor.get('source_project_id'), environment['source_tenant_id'])).fetchone():
                            raise PlatformOperationError('The approved parent supervisor or review project is no longer available.')
                    elif supervisor is not None:
                        raise PlatformOperationError('Supervisor delegation is allowed only for an explicitly isolated clean workspace.')
                    request_key = hashlib.sha256(canonical_json({'client_id':bootstrap_actor.client_id,**subject}).encode()).hexdigest()
                    existing = db.execute('SELECT * FROM deployment_worker_bootstrap WHERE tenant_id=? AND request_key=?',(self.tenant_id,request_key)).fetchone()
                    if existing:
                        if not db.execute('SELECT 1 FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1',(existing['worker_id'],self.tenant_id)).fetchone():
                            raise PlatformConflictError('This enrollment was revoked; administrator inspection is required.')
                        if environment is not None and not db.execute("SELECT 1 FROM deployment_worker_supervisor_bindings WHERE target_tenant_id=? AND target_project_id=? AND source_tenant_id=? AND source_worker_id=? AND target_worker_id=?", (self.tenant_id, project_id, supervisor['source_tenant_id'], supervisor['source_worker_id'], existing['worker_id'])).fetchone():
                            raise PlatformConflictError('The recorded clean-workspace supervisor binding is missing; administrator inspection is required.')
                        db.commit()
                        return self.bootstrap_public(existing, delegated=environment is not None)
                db.execute("INSERT INTO deployment_workers (id,tenant_id,name,token_hash,base_image,created_at) VALUES (?,?,?,?,?,?)",
                           (worker_id, self.tenant_id, name, hashlib.sha256(token.encode()).hexdigest(), base_image, time.time()))
                if bootstrap_actor is not None:
                    db.execute("""INSERT INTO deployment_worker_bootstrap
                        (tenant_id,request_key,worker_id,project_id,token_secret,expires_at,approved_by)
                        VALUES (?,?,?,?,?,?,?)""",(self.tenant_id,request_key,worker_id,project_id,encrypt_secret(token),time.time()+3600,str(approval.get('approved_by') or bootstrap_actor.client_id)))
                    row = db.execute('SELECT * FROM deployment_worker_bootstrap WHERE worker_id=?',(worker_id,)).fetchone()
                    if environment is not None:
                        db.execute("INSERT INTO deployment_worker_supervisor_bindings VALUES (?,?,?,?,?,?,?)", (supervisor['source_tenant_id'], supervisor['source_worker_id'], self.tenant_id, project_id, worker_id, str(approval.get('approved_by') or bootstrap_actor.client_id), time.time()))
                    result = self.bootstrap_public(row, delegated=environment is not None)
                else:
                    result = {"worker_id": worker_id, "token": token}
                db.commit()
                return result
            except BaseException:
                db.rollback()
                raise

    @staticmethod
    def bootstrap_schema(db):
        db.execute("""CREATE TABLE IF NOT EXISTS deployment_worker_bootstrap (
            tenant_id TEXT NOT NULL,request_key TEXT NOT NULL,worker_id TEXT NOT NULL UNIQUE,
            project_id TEXT NOT NULL,token_secret TEXT,expires_at REAL NOT NULL,
            approved_by TEXT NOT NULL,consumed_at REAL,claim_id TEXT,claim_until REAL,
            PRIMARY KEY(tenant_id,request_key))""")
        columns = {row[1] for row in db.execute("PRAGMA table_info(deployment_worker_bootstrap)")}
        if 'claim_id' not in columns: db.execute('ALTER TABLE deployment_worker_bootstrap ADD COLUMN claim_id TEXT')
        if 'claim_until' not in columns: db.execute('ALTER TABLE deployment_worker_bootstrap ADD COLUMN claim_until REAL')

    @staticmethod
    def bootstrap_public(row, *, delegated=False):
        return {'worker_id':row['worker_id'],'project_id':row['project_id'],
                'state':'enrolled','runtime_readiness':'not_assessed',
                'bootstrap_state':'consumed' if row['consumed_at'] is not None else 'expired' if row['expires_at'] <= time.time() else 'pending_supervisor_setup' if delegated else 'pending_operator_setup',
                'bootstrap_expires_at':row['expires_at'],
                'next_action':'The explicitly approved parent supervisor will start only Lynewright first-party worker agents for this project. No worker credential is returned to MCP.' if delegated else 'An authorized host operator must consume the one-time bootstrap credential locally and start the first-party agents. No host commands or credentials are exposed through MCP. Then check deployments.workers for live readiness.'}

    @staticmethod
    def claim_supervised_bootstrap(store, identity: dict, *, target_tenant_id: str, target_project_id: str, claim_id: str) -> dict:
        with store.connection() as db:
            IntegrationDeployments.schema(db); IntegrationDeployments.bootstrap_schema(db)
            db.commit(); db.execute('BEGIN IMMEDIATE')
            try:
                binding = db.execute("""SELECT b.target_worker_id FROM deployment_worker_supervisor_bindings b
                    JOIN deployment_workers s ON s.id=b.source_worker_id AND s.tenant_id=b.source_tenant_id AND s.enabled=1
                    JOIN mcp_clean_environments e ON e.tenant_id=b.target_tenant_id AND e.project_id=b.target_project_id AND e.source_tenant_id=b.source_tenant_id
                    JOIN tenant_projects p ON p.project_id=b.target_project_id AND p.tenant_id=b.target_tenant_id AND p.status='active'
                    JOIN tenants t ON t.id=b.target_tenant_id AND t.status='active'
                    WHERE b.source_tenant_id=? AND b.source_worker_id=? AND b.target_tenant_id=? AND b.target_project_id=?""",
                    (identity['tenant_id'], identity['id'], target_tenant_id, target_project_id)).fetchone()
                if binding is None:
                    raise PlatformNotFoundError('No approved clean-workspace delegation exists for this worker and target.')
                row = db.execute("""SELECT b.*,w.enabled,w.base_image FROM deployment_worker_bootstrap b
                    JOIN deployment_workers w ON w.id=b.worker_id AND w.tenant_id=b.tenant_id
                    WHERE b.tenant_id=? AND b.project_id=? AND b.worker_id=?""",
                    (target_tenant_id, target_project_id, binding['target_worker_id'])).fetchone()
                if row is None or not row['enabled']:
                    raise PlatformConflictError('The approved worker bootstrap is missing, expired or revoked.')
                if row['consumed_at'] is not None:
                    db.commit(); return {'status':'consumed','worker_id':row['worker_id']}
                if row['expires_at'] <= time.time():
                    raise PlatformConflictError('The approved worker bootstrap is missing, expired or revoked.')
                if not row['token_secret']:
                    raise PlatformConflictError('The approved worker credential is unavailable; administrator inspection is required.')
                now = time.time()
                if row['claim_id'] and row['claim_id'] != claim_id and row['claim_until'] and row['claim_until'] > now:
                    raise PlatformConflictError('Another approved bootstrap handoff is active.')
                db.execute('UPDATE deployment_worker_bootstrap SET claim_id=?,claim_until=? WHERE tenant_id=? AND worker_id=?',
                           (claim_id, now + 300, target_tenant_id, row['worker_id']))
                token = decrypt_secret(row['token_secret'])
                db.commit()
                return {'status':'claimed','worker_id':row['worker_id'],'target_tenant_id':target_tenant_id,
                        'target_project_id':target_project_id,'base_image':row['base_image'],'token':token,
                        'claim_id':claim_id,'claim_until':now + 300}
            except BaseException:
                db.rollback(); raise

    @staticmethod
    def acknowledge_supervised_bootstrap(store, identity: dict, *, target_tenant_id: str, target_project_id: str, claim_id: str) -> dict:
        with store.connection() as db:
            IntegrationDeployments.schema(db); IntegrationDeployments.bootstrap_schema(db)
            db.commit(); db.execute('BEGIN IMMEDIATE')
            try:
                row = db.execute("""SELECT b.* FROM deployment_worker_supervisor_bindings d
                    JOIN deployment_workers s ON s.id=d.source_worker_id AND s.tenant_id=d.source_tenant_id AND s.enabled=1
                    JOIN deployment_workers w ON w.id=d.target_worker_id AND w.tenant_id=d.target_tenant_id AND w.enabled=1
                    JOIN mcp_clean_environments e ON e.tenant_id=d.target_tenant_id AND e.project_id=d.target_project_id AND e.source_tenant_id=d.source_tenant_id
                    JOIN tenant_projects p ON p.project_id=d.target_project_id AND p.tenant_id=d.target_tenant_id AND p.status='active'
                    JOIN tenants t ON t.id=d.target_tenant_id AND t.status='active'
                    JOIN deployment_worker_bootstrap b ON b.tenant_id=d.target_tenant_id AND b.project_id=d.target_project_id AND b.worker_id=d.target_worker_id
                    WHERE d.source_tenant_id=? AND d.source_worker_id=? AND d.target_tenant_id=? AND d.target_project_id=?""",
                    (identity['tenant_id'], identity['id'], target_tenant_id, target_project_id)).fetchone()
                if row is None:
                    raise PlatformNotFoundError('No approved clean-workspace delegation exists for this worker and target.')
                if row['consumed_at'] is not None and row['claim_id'] == claim_id:
                    db.commit(); return {'status':'consumed','worker_id':row['worker_id']}
                if row['claim_id'] != claim_id or not row['claim_until'] or row['claim_until'] < time.time() or row['expires_at'] <= time.time() or row['consumed_at'] is not None:
                    raise PlatformConflictError('The worker bootstrap lease is stale or belongs to another claim.')
                db.execute('UPDATE deployment_worker_bootstrap SET token_secret=NULL,consumed_at=? WHERE tenant_id=? AND worker_id=?',
                           (time.time(), target_tenant_id, row['worker_id']))
                db.commit(); return {'status':'consumed','worker_id':row['worker_id']}
            except BaseException:
                db.rollback(); raise

    def consume_worker_bootstrap(self, worker_id: str) -> dict:
        """Local host-operator handoff only; deliberately not exposed over MCP/HTTP."""
        with self.store.connection() as db:
            self.schema(db)
            self.bootstrap_schema(db)
            db.commit()
            db.execute('BEGIN IMMEDIATE')
            try:
                row = db.execute("""SELECT b.*,w.enabled,w.base_image FROM deployment_worker_bootstrap b
                    JOIN deployment_workers w ON w.id=b.worker_id AND w.tenant_id=b.tenant_id
                    WHERE b.tenant_id=? AND b.worker_id=?""",(self.tenant_id,worker_id)).fetchone()
                if row is None or not row['enabled'] or row['consumed_at'] is not None or row['expires_at'] <= time.time():
                    raise PlatformConflictError('Worker bootstrap is missing, expired, revoked or already consumed.')
                token = decrypt_secret(row['token_secret'])
                db.execute('UPDATE deployment_worker_bootstrap SET token_secret=NULL,consumed_at=? WHERE tenant_id=? AND worker_id=?',(time.time(),self.tenant_id,worker_id))
                db.commit()
                return {'worker_id':worker_id,'tenant_id':self.tenant_id,'base_image':row['base_image'],'token':token}
            except BaseException:
                db.rollback()
                raise

    def workers(self) -> list[dict]:
        from app.services.source_builds import source_worker_summary
        from app.services.source_runtimes import runtime_worker_summary
        with self.store.connection() as db:
            self.schema(db)
            return [dict(row) | source_worker_summary(db, self.tenant_id, row["id"]) | runtime_worker_summary(db, self.tenant_id, row["id"]) | {
                "supported_deployment_kinds": ["package", "container"],
            } for row in db.execute("SELECT id,name,base_image,enabled,last_seen FROM deployment_workers WHERE tenant_id=?", (self.tenant_id,))]

    def authenticate(self, token: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = db.execute("SELECT id,tenant_id,base_image FROM deployment_workers WHERE token_hash=? AND enabled=1",
                             (hashlib.sha256(token.encode()).hexdigest(),)).fetchone()
        if row is None:
            raise PlatformNotFoundError("Deployment worker credential is invalid or revoked.")
        return dict(row)

    def _row(self, db, deployment_id: str, *, project_id: str = "", client_id: str = "") -> dict:
        row = db.execute("SELECT * FROM integration_deployments WHERE id=? AND tenant_id=?", (deployment_id, self.tenant_id)).fetchone()
        if row is None or (project_id and row["project_id"] != project_id) or (client_id and row["client_id"] != client_id):
            raise PlatformNotFoundError("Deployment was not found in this scope.")
        return dict(row)

    def _current(self, row: dict, *, disabled: bool = False) -> tuple[dict, DeploymentIntent]:
        from app.services.tenancy import require_project_in_tenant
        require_project_in_tenant(tenant_id=self.tenant_id, project_id=row["project_id"])
        intent = DeploymentIntent.model_validate_json(row["intent_json"])
        if hashlib.sha256(canonical_json(intent).encode()).hexdigest() != row["intent_hash"]:
            raise PlatformConflictError("Deployment intent integrity check failed.")
        snapshot = json.loads(row["snapshot_json"])
        # The approval covers this integration's signed entry, not the whole
        # index: publishing another version or entry bumps the serial and the
        # index hash, and must not take every running adapter down. The entry
        # still has to be present, unyanked, byte-identical, and signed by a
        # key that is trusted now (installation_snapshot enforces the last).
        current = CatalogueService().installation_snapshot(intent.integration_id, snapshot["entry"]["version"])
        if current["entry"] != snapshot["entry"]:
            raise PlatformConflictError("Catalogue trust or approved deployment inputs changed.")
        integration = IntegrationRegistry(self.store, tenant_id=self.tenant_id).get(intent.integration_id)
        if manifest_hash(integration["manifest"]) != intent.manifest_sha256:
            raise PlatformConflictError("Installed integration manifest changed.")
        if disabled and integration["enabled"] and not intent.replaces_deployment_id:
            raise PlatformConflictError("Deployment requires a disabled integration; do not replace a running integration.")
        provenance = get_provenance(self.store, self.tenant_id, intent.integration_id) or {}
        if provenance.get("status") != "current" or provenance.get("kind") != "catalogue":
            raise PlatformConflictError("Integration provenance is not current trusted catalogue provenance.")
        return integration, intent

    def prepare(self, *, installation_id: str, worker_id: str, project_id: str, client_id: str, actor: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            IntegrationInstallRequests._schema(db)
            staged = db.execute("SELECT * FROM integration_install_requests WHERE id=? AND tenant_id=? AND project_id=?",
                                (installation_id, self.tenant_id, project_id)).fetchone()
            if staged is None or (client_id and staged["client_id"] != client_id) or staged["state"] != "staged":
                raise PlatformNotFoundError("A completed staged installation is required in this connection's project.")
            worker = db.execute("SELECT * FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1", (worker_id, self.tenant_id)).fetchone()
            if worker is None:
                raise PlatformNotFoundError("An enabled enrolled worker is required.")
        snapshot = json.loads(staged["snapshot_json"])
        entry = snapshot["entry"]
        integration = IntegrationRegistry(self.store, tenant_id=self.tenant_id).get(staged["integration_id"])
        if not integration["manifest"].get("provides"):
            raise PlatformValidationError("The installed artifact declares no executable adapter contracts; a container image alone is insufficient.")
        permissions = entry.get("permissions", {})
        if permissions.get("egress") != "none":
            raise PlatformValidationError("This worker slice supports offline runtimes only; direct internet egress is not available.")
        deployment_id = _id("dep_")
        fields = dict(schema_version=1, deployment_id=deployment_id, tenant_id=self.tenant_id, project_id=project_id,
            integration_id=integration["id"], worker_id=worker_id, kind=entry["kind"],
            image=worker["base_image"] if entry["kind"] == "package" else entry["source"],
            manifest_module=integration.get("source_entrypoint") or "", manifest_sha256=manifest_hash(integration["manifest"]),
            cpu_millis=int(entry["limits"]["cpus"] * 1000), memory_bytes=entry["limits"]["memory_mb"] * 1024 * 1024,
            pids=entry["limits"]["pids"], egress="none")
        if entry["kind"] == "package":
            package = _package_directory(integration)
            if package is None:
                raise PlatformValidationError("Verified package directory is unavailable.")
            path = package[0] / package[1]
            if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
                raise PlatformValidationError("Wheel must be a private managed regular file.")
            size = path.stat().st_size
            if not 1 <= size <= 100_000_000:
                raise PlatformValidationError("Wheel exceeds the deployment transfer limit.")
            if hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
                raise PlatformValidationError("Staged wheel no longer matches its approved digest.")
            fields.update(wheel_filename=package[1], wheel_sha256=entry["sha256"], wheel_bytes=size)
        intent = DeploymentIntent.model_validate(fields)
        encoded = canonical_json(intent)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        row = dict(tenant_id=self.tenant_id, project_id=project_id, intent_json=encoded, intent_hash=digest, snapshot_json=staged["snapshot_json"])
        self._current(row, disabled=True)
        with self.store.connection() as db:
            db.execute("""INSERT INTO integration_deployments
                (id,tenant_id,project_id,client_id,installation_id,integration_id,worker_id,intent_json,intent_hash,
                 snapshot_json,state,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,'awaiting_approval',?,?,?)""",
                (deployment_id,self.tenant_id,project_id,client_id,installation_id,integration["id"],worker_id,encoded,digest,
                 staged["snapshot_json"],actor,time.time(),time.time()+600))
            db.commit()
        return self.get(deployment_id, project_id=project_id, client_id=client_id)

    def prepare_replacement(self, *, integration_id: str, project_id: str, client_id: str, actor: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            target = db.execute("SELECT deployment_id FROM deployment_targets WHERE tenant_id=? AND integration_id=?",
                                (self.tenant_id, integration_id)).fetchone()
            if target is None:
                raise PlatformNotFoundError("No managed deployment exists for this integration.")
            previous = self._row(db, target["deployment_id"], project_id=project_id)
            self._require_replaceable(db, previous)
        _, old_intent = self._current(previous)
        fields = old_intent.model_dump(mode="json")
        fields.update(deployment_id=_id("dep_"), replaces_deployment_id=previous["id"])
        intent = DeploymentIntent.model_validate(fields)
        encoded = canonical_json(intent)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        with self.store.connection() as db, db:
            pending = db.execute("SELECT id FROM integration_deployments WHERE tenant_id=? AND integration_id=? AND state='awaiting_approval' AND expires_at>?",
                                 (self.tenant_id, integration_id, time.time())).fetchone()
            if pending:
                raise PlatformConflictError("A deployment approval is already pending; inspect it instead of creating a duplicate.")
            db.execute("""INSERT INTO integration_deployments
                (id,tenant_id,project_id,client_id,installation_id,integration_id,worker_id,intent_json,intent_hash,
                 snapshot_json,state,created_by,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,'awaiting_approval',?,?,?)""",
                (intent.deployment_id,self.tenant_id,project_id,client_id,previous["installation_id"],integration_id,
                 previous["worker_id"],encoded,digest,previous["snapshot_json"],actor,time.time(),time.time()+600))
        return self.get(intent.deployment_id,project_id=project_id,client_id=client_id)

    def _require_replaceable(self, db, previous: dict) -> None:
        if previous["state"] != "needs_attention":
            raise PlatformConflictError("Only a failed deployment needing attention may be replaced.")
        if db.execute("SELECT 1 FROM integration_runner_tokens WHERE tenant_id=? AND integration_id=? AND revoked_at IS NULL",
                      (self.tenant_id, previous["integration_id"])).fetchone():
            raise PlatformConflictError("Replacement requires all previous runner credentials to be revoked.")
        if not db.execute("SELECT 1 FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1",
                          (previous["worker_id"],self.tenant_id)).fetchone():
            raise PlatformConflictError("The previous deployment worker is no longer enabled.")

    def get(self, deployment_id: str, *, project_id: str = "", client_id: str = "") -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db, deployment_id, project_id=project_id, client_id=client_id)
        recent = time.time() - float(row["observed_at"] or 0) < 45 and time.time() - float(row["ready_at"] or 0) < 45
        try:
            integration = IntegrationRegistry(self.store,tenant_id=self.tenant_id).get(row["integration_id"])
            matches=manifest_hash(integration["manifest"])==json.loads(row["intent_json"])["manifest_sha256"]
        except PlatformNotFoundError:
            integration={"name":row["integration_id"]}
            matches=False
        return {key: row[key] for key in ("id","project_id","integration_id","worker_id","state","intent_hash","created_at","approved_by","error_code")} | {
            "intent": json.loads(row["intent_json"]), "expires_at": row["expires_at"], "integration_name": integration["name"],
            "runtime_ready": row["state"] == "ready" and recent and matches,
            "functional_execution_verified": False, "integration_auto_enabled": False,
            "approval": "A human must approve this exact intent with deployments.approve through MCP elicitation, or through the linked Telegram reviewer when the client cannot display an approval prompt. Assistant-supplied decisions are ignored.",
        }

    def prepare_enable(self, deployment_id: str, *, project_id: str, client_id: str) -> dict:
        """Review the exact live deployment and its manifest grants separately from hosting."""
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db, deployment_id, project_id=project_id, client_id=client_id)
            target = db.execute('SELECT deployment_id FROM deployment_targets WHERE tenant_id=? AND integration_id=?',
                                (self.tenant_id, row['integration_id'])).fetchone()
            worker = db.execute('SELECT 1 FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1',
                                (row['worker_id'], self.tenant_id)).fetchone()
            runner = db.execute('SELECT 1 FROM integration_runner_tokens WHERE id=? AND tenant_id=? AND revoked_at IS NULL',
                                (row['runner_id'], self.tenant_id)).fetchone()
        integration, intent = self._current(row)
        if not target or target['deployment_id'] != deployment_id or not worker or not runner or not self.get(
                deployment_id, project_id=project_id, client_id=client_id)['runtime_ready']:
            raise PlatformConflictError('Only the current, healthy, trusted deployment can be enabled.')
        summary = {'deployment_id': deployment_id, 'intent_hash': row['intent_hash'],
                   'tenant_id': self.tenant_id, 'project_id': project_id,
                   'integration_id': integration['id'], 'manifest_sha256': intent.manifest_sha256,
                   'granted_capabilities': sorted(integration.get('requested_capabilities') or []),
                   'permission_mode': 'custom', 'scope': 'tenant-wide'}
        return {'summary': summary, 'summary_hash': hashlib.sha256(canonical_json(summary).encode()).hexdigest(),
                'enabled': bool(integration['enabled'])}

    def enable(self, deployment_id: str, *, project_id: str, client_id: str, summary_hash: str, actor) -> dict:
        from app.services.mcp_human_approval import current_human_approval
        from app.services.mcp_environments import oauth_owner_grant
        from app.services.integration_host import management_service
        with self.store.connection() as db:
            oauth_owner_grant(db, actor, 'integrations:install')
        preview = self.prepare_enable(deployment_id, project_id=project_id, client_id=client_id)
        approval = current_human_approval() or {}
        subject = {'deployment_id': deployment_id, 'summary_hash': summary_hash}
        if (actor.tenant_id != self.tenant_id or actor.client_id != client_id or preview['summary_hash'] != summary_hash
                or approval.get('decision') != 'approve' or approval.get('approval_subject') != subject
                or approval.get('approval_project_id') != project_id):
            raise PlatformOperationError('Exact human approval for this deployment enablement is required.')
        manager = management_service(self.tenant_id, str(approval.get('approved_by') or actor.client_id))
        summary = preview['summary']
        manager.ensure_runtime_definition_registered(summary['integration_id'])
        manager.set_authorization(summary['integration_id'], permission_mode='custom',
                                  granted_capabilities=summary['granted_capabilities'])
        if not preview['enabled']:
            manager.set_integration_enabled(summary['integration_id'], enabled=True)
        elif not manager.lifecycle.is_active(summary['integration_id']):
            manager.lifecycle.activate(summary['integration_id'])
        return {**preview, 'status': 'enabled', 'enabled': True}

    def refresh_approval_window(self, deployment_id: str, *, intent_hash: str, project_id: str, client_id: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db,deployment_id,project_id=project_id,client_id=client_id)
        if row['state'] != 'awaiting_approval' or row['intent_hash'] != intent_hash:
            raise PlatformConflictError('Only an unchanged pending deployment can be reviewed again.')
        intent = DeploymentIntent.model_validate_json(row['intent_json'])
        self._current(row,disabled=not bool(intent.replaces_deployment_id))
        with self.store.connection() as db, db:
            changed = db.execute("UPDATE integration_deployments SET expires_at=? WHERE tenant_id=? AND id=? AND client_id=? AND project_id=? AND state='awaiting_approval' AND intent_hash=?",
                (time.time()+600,self.tenant_id,deployment_id,client_id,project_id,intent_hash)).rowcount
            if changed != 1:
                raise PlatformConflictError('The deployment changed while renewing its review window.')
        return self.get(deployment_id,project_id=project_id,client_id=client_id)

    def approve(self, deployment_id: str, *, intent_hash: str, actor: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            IntegrationRunnerService.ensure_schema(db)
            row = self._row(db, deployment_id)
        intent = DeploymentIntent.model_validate_json(row["intent_json"])
        self._current(row, disabled=not bool(intent.replaces_deployment_id))
        if row["state"] != "awaiting_approval" or row["expires_at"] < time.time() or row["intent_hash"] != intent_hash:
            raise PlatformConflictError("Review the current unexpired deployment preview before approval.")
        runner_token = "crn_" + secrets.token_urlsafe(36)
        runner_id = _id("rtn_")
        with self.store.connection() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                current = self._row(db, deployment_id)
                if current["state"] != "awaiting_approval" or current["expires_at"] < time.time():
                    raise PlatformConflictError("Deployment approval is no longer available.")
                if not db.execute("SELECT 1 FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1", (row["worker_id"],self.tenant_id)).fetchone():
                    raise PlatformConflictError("The selected deployment worker was revoked.")
                if db.execute("SELECT 1 FROM integration_runner_tokens WHERE tenant_id=? AND integration_id=? AND revoked_at IS NULL", (self.tenant_id,row["integration_id"])).fetchone():
                    raise PlatformConflictError("A runner credential already exists. Deployment will not rotate or replace an existing runner.")
                if intent.replaces_deployment_id:
                    previous = self._row(db,intent.replaces_deployment_id,project_id=row["project_id"])
                    self._require_replaceable(db,previous)
                    expected = DeploymentIntent.model_validate_json(previous["intent_json"]).model_dump(mode="json")
                    expected.update(deployment_id=intent.deployment_id,replaces_deployment_id=previous["id"])
                    if intent.model_dump(mode="json") != expected:
                        raise PlatformConflictError("Replacement must preserve the exact approved deployment inputs.")
                    changed = db.execute("UPDATE deployment_targets SET deployment_id=? WHERE tenant_id=? AND integration_id=? AND deployment_id=?",
                                         (deployment_id,self.tenant_id,row["integration_id"],previous["id"])).rowcount
                    if changed != 1:
                        raise PlatformConflictError("The previous deployment reservation changed.")
                elif db.execute("SELECT 1 FROM deployment_targets WHERE tenant_id=? AND integration_id=?", (self.tenant_id,row["integration_id"])).fetchone():
                    raise PlatformConflictError("This integration already has a deployment reservation; reconcile it before replacement.")
                now = time.time()
                if not intent.replaces_deployment_id:
                    db.execute("INSERT INTO deployment_targets VALUES (?,?,?)", (self.tenant_id,row["integration_id"],deployment_id))
                db.execute("INSERT INTO deployment_approvals VALUES (?,?,?,?)", (deployment_id,intent_hash,actor,now))
                db.execute("INSERT INTO integration_runner_tokens (id,token_hash,tenant_id,integration_id,created_at) VALUES (?,?,?,?,?)",
                           (runner_id,hashlib.sha256(runner_token.encode()).hexdigest(),self.tenant_id,row["integration_id"],datetime.now(UTC).isoformat()))
                db.execute("UPDATE integration_deployments SET state='queued',approved_by=?,approved_at=?,dispatch_until=?,runner_id=?,runner_secret=? WHERE id=?",
                           (actor,now,now+900,runner_id,encrypt_secret(runner_token),deployment_id))
                db.commit()
            except BaseException:
                db.rollback()
                raise
        return self.get(deployment_id)

    def _worker_row(self, db, identity: dict, deployment_id: str) -> dict:
        if identity["tenant_id"] != self.tenant_id:
            raise PlatformNotFoundError("Worker is outside this tenant.")
        row = self._row(db, deployment_id)
        worker = db.execute("SELECT enabled FROM deployment_workers WHERE id=? AND tenant_id=?", (identity["id"],self.tenant_id)).fetchone()
        if worker is None or not worker["enabled"] or row["worker_id"] != identity["id"]:
            raise PlatformNotFoundError("Deployment is not assigned to this active worker.")
        return row

    def claim(self, identity: dict) -> dict | None:
        with self.store.connection() as db:
            self.schema(db)
            # last_seen is a liveness display, not a lease: refresh it when it has aged,
            # so a worker with nothing to do does not write on every look.
            now = time.time()
            seen = db.execute("SELECT last_seen FROM deployment_workers WHERE id=? AND tenant_id=? AND enabled=1", (identity["id"],self.tenant_id)).fetchone()
            if seen is not None and (seen["last_seen"] is None or now - seen["last_seen"] >= get_settings().worker_last_seen_refresh_seconds):
                db.execute("UPDATE deployment_workers SET last_seen=? WHERE id=? AND tenant_id=? AND enabled=1", (now,identity["id"],self.tenant_id))
                db.commit()
            # A first observation follows the worker's durable running checkpoint.
            # It must never become a new deployment dispatch merely because the
            # runtime heartbeat is late (or the integration was then enabled).
            row = db.execute("SELECT id FROM integration_deployments WHERE tenant_id=? AND worker_id=? AND state IN ('queued','deploying') ORDER BY created_at,id LIMIT 1", (self.tenant_id,identity["id"])).fetchone()
            if row is None: return None
            selected = self._worker_row(db, identity, row["id"])
        try:
            self._current(selected, disabled=True)
            if time.time() > selected["dispatch_until"]:
                raise PlatformConflictError("Deployment dispatch window expired.")
        except Exception:
            self.observe(identity, selected["id"], error_code="deployment_authorization_changed")
            return None
        with self.store.connection() as db:
            db.execute("UPDATE integration_deployments SET state='deploying' WHERE id=? AND state='queued'", (selected["id"],))
            db.commit()
        return {"intent": json.loads(selected["intent_json"]), "intent_hash": selected["intent_hash"],
                "dispatch_until": selected["dispatch_until"], "runner_token": decrypt_secret(selected["runner_secret"])}

    def check_lease(self, identity: dict, deployment_id: str) -> dict:
        with self.store.connection() as db:
            self.schema(db)
            row = self._worker_row(db, identity, deployment_id)
            approval = db.execute("SELECT intent_hash FROM deployment_approvals WHERE deployment_id=?", (deployment_id,)).fetchone()
            runner = db.execute("SELECT revoked_at FROM integration_runner_tokens WHERE id=? AND tenant_id=? AND integration_id=?",
                                (row["runner_id"], self.tenant_id, row["integration_id"])).fetchone()
        if row["state"] not in {"deploying", "awaiting_readiness", "ready", "needs_attention"}:
            return {"active": False, "terminal": True, "reason": "deployment_not_active"}
        if not approval or approval["intent_hash"] != row["intent_hash"]:
            return {"active": False, "terminal": False, "reason": "approval_changed", "intent_hash": row["intent_hash"]}
        if not runner or runner["revoked_at"]:
            return {"active": False, "terminal": True, "reason": "runner_revoked"}
        intent = DeploymentIntent.model_validate_json(row["intent_json"])
        if hashlib.sha256(canonical_json(intent).encode()).hexdigest() != row["intent_hash"]:
            return {"active": False, "terminal": False, "reason": "intent_changed", "intent_hash": row["intent_hash"]}
        try:
            self._current(row, disabled=False)
        except Exception:
            return {"active": False, "terminal": False, "reason": "approved_inputs_changed", "intent_hash": row["intent_hash"]}
        was_ready = row["ready_manifest"] == intent.manifest_sha256 and row["ready_at"] is not None
        if not was_ready and (not row["dispatch_until"] or time.time() > row["dispatch_until"]):
            return {"active": False, "terminal": True, "reason": "dispatch_expired"}
        return {"active": True, "terminal": False, "reason": "", "intent_hash": row["intent_hash"],
                "image_id": row["image_id"] or "", "state": row["state"]}

    def wheel(self, identity: dict, deployment_id: str) -> tuple[Path, DeploymentIntent]:
        with self.store.connection() as db:
            self.schema(db)
            row = self._worker_row(db, identity, deployment_id)
        if row["state"] not in {"deploying","awaiting_readiness"} or time.time() > row["dispatch_until"]:
            raise PlatformConflictError("Deployment is not admitted for artifact transfer.")
        integration, intent = self._current(row, disabled=True)
        package = _package_directory(integration)
        if intent.kind != "package" or package is None:
            raise PlatformNotFoundError("Deployment has no managed wheel.")
        return package[0] / package[1], intent

    def observe(self, identity: dict, deployment_id: str, *, image_id: str = "", error_code: str = "", recoverable: bool = False) -> dict:
        if error_code and not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", error_code):
            raise PlatformValidationError("Deployment error code is invalid.")
        if recoverable and error_code != "runtime_start_failed":
            raise PlatformValidationError("Only an existing-container restart failure can keep a deployment lease recoverable.")
        if not error_code and not re.fullmatch(r"sha256:[a-f0-9]{64}", image_id):
            raise PlatformValidationError("Worker must report the immutable runtime image ID.")
        with self.store.connection() as db:
            self.schema(db)
            row = self._worker_row(db, identity, deployment_id)
            if row["state"] not in {"deploying","awaiting_readiness","ready","needs_attention"}:
                return self.get(deployment_id)
            if not error_code and row["image_id"] and row["image_id"] != image_id:
                raise PlatformConflictError("Running image identity changed.")
            state = "needs_attention" if error_code else "awaiting_readiness"
            now = time.time()
            if not error_code and row["ready_manifest"] == json.loads(row["intent_json"])["manifest_sha256"]:
                state = "ready"
            db.execute("UPDATE integration_deployments SET state=?,image_id=COALESCE(image_id,?),observed_at=?,error_code=? WHERE id=?",
                       (state,image_id or None,now,error_code or None,deployment_id))
            if error_code and not recoverable:
                db.execute("UPDATE integration_runner_tokens SET revoked_at=? WHERE id=?", (datetime.now(UTC).isoformat(),row["runner_id"]))
            db.commit()
        return self.get(deployment_id)
