"""Approved source images hosted behind an enrolled worker's finite MCP relay."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
import uuid

from app.services.integration_install_policy import current_install_policy

from execution_contracts import canonical_json
from execution_contracts.source_runtime import SourceRuntimeIntent, SourceRuntimeWorkerCapabilities
from execution_contracts.source_runtime import CompanionService
from execution_contracts.mcp_service import TRANSPORT_RECIPE_SHA256
from execution_contracts.network_recipe import BROKER_RECIPE_SHA256
from app.services.source_builds import DISABLED_WORKERS, SourceBuilds, source_build_policy
from app.services.source_resource_limits import effective_runtime_caps
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformValidationError
from app.services.work_watch import pending_probe

# What a waiting claim is woken for; the claims themselves still decide what is handed out.
CLAIM_PROBE = pending_probe("SELECT worker_id AS key,id||':'||state AS token FROM source_runtimes WHERE state IN ('queued','stop_requested') ORDER BY id", DISABLED_WORKERS)
RELAY_PROBE = pending_probe("SELECT worker_id AS key,id AS token FROM source_mcp_requests WHERE state IN ('queued') ORDER BY id", DISABLED_WORKERS)


_UNAVAILABLE = object()
# Older workers omitted error_code; the reboot path wrote runtime_container_not_running.
_RECOVERABLE_ATTENTION_CODES = {
    "", "broker_companion_start_failed", "broker_companion_unhealthy", "container_not_running",
    "runtime_container_not_running",
    "runtime_requires_attention", "runtime_start_failed", "worker_capacity_exhausted",
}


def runtime_worker_summary(db, tenant_id, worker_id):
    result = {"private_mcp_ready": False, "private_mcp_status": "disabled"}
    if os.getenv("LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED") != "1" or os.getenv("LYNEWRIGHT_SOURCE_BUILDS_ENABLED") != "1":
        return result
    if current_install_policy() == "catalogue-only":
        return result | {"private_mcp_status": "policy_blocked"}
    worker = db.execute("SELECT enabled FROM deployment_workers WHERE id=? AND tenant_id=?", (worker_id, tenant_id)).fetchone()
    if not worker or not worker[0]: return result | {"private_mcp_status": "revoked"}
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_runtime_capabilities'").fetchone():
        return result | {"private_mcp_status": "not_configured"}
    row = db.execute("SELECT * FROM source_runtime_capabilities WHERE tenant_id=? AND worker_id=?", (tenant_id, worker_id)).fetchone()
    if not row or row["received_at"] < time.time() - 45: return result | {"private_mcp_status": "unavailable"}
    try: caps = SourceRuntimeWorkerCapabilities.model_validate_json(row["report_json"])
    except ValueError: return result | {"private_mcp_status": "invalid_report"}
    # Report the limits admission will actually apply (admin settings within the host ceiling).
    caps = effective_runtime_caps(db, tenant_id, caps)
    ready = caps.private_mcp_enabled and caps.rootless_podman and caps.cgroup_v2 and caps.network_isolated and caps.transport_recipe_sha256 == TRANSPORT_RECIPE_SHA256
    return {"private_mcp_ready": bool(ready), "private_mcp_status": "available" if ready else "unavailable",
            "private_mcp_capabilities":caps.model_dump(mode='json'),
            "companion_policy":{"registries":["docker.io","ghcr.io","quay.io"],"transport":"managed HTTP proxy with Python relay",
                "service_origin":"http://NAME.lynewright.invalid:PORT","credential_refs_supported":False,
                "service_schema":CompanionService.model_json_schema()}}


class SourceRuntimes:
    def __init__(self, store=None, *, tenant_id="ten_default"):
        source_build_policy()
        if os.getenv("LYNEWRIGHT_SOURCE_RUNTIMES_ENABLED") != "1":
            raise PlatformOperationError("Managed private MCP runtimes are disabled.")
        self.builds = SourceBuilds(store, tenant_id=tenant_id)
        self.store, self.tenant_id = self.builds.store, tenant_id

    @staticmethod
    def schema(db):
        SourceBuilds.schema(db)
        db.executescript("""
        CREATE TABLE IF NOT EXISTS source_runtime_capabilities(
          worker_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,report_json TEXT NOT NULL,received_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS source_runtimes(
          id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,client_id TEXT NOT NULL,
          worker_id TEXT NOT NULL,build_id TEXT NOT NULL,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,
          state TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL,lease_id TEXT,
          capacity_held INTEGER NOT NULL DEFAULT 0,
          observed_at REAL NOT NULL DEFAULT 0,error_code TEXT NOT NULL DEFAULT '',error_detail TEXT NOT NULL DEFAULT '');
        CREATE TABLE IF NOT EXISTS source_runtime_approvals(
          runtime_id TEXT PRIMARY KEY,intent_hash TEXT NOT NULL,actor TEXT NOT NULL,approved_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS source_mcp_requests(
          id TEXT PRIMARY KEY,runtime_id TEXT NOT NULL,worker_id TEXT NOT NULL,state TEXT NOT NULL,
          payload_json TEXT NOT NULL,headers_json TEXT NOT NULL,created_at REAL NOT NULL,expires_at REAL NOT NULL,
          lease_id TEXT,response_json TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE IF NOT EXISTS source_runtime_checks(
          id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,client_id TEXT NOT NULL,
          integration_id TEXT NOT NULL,connection_id TEXT NOT NULL,runtime_id TEXT NOT NULL,
          active_runtime_id TEXT NOT NULL,active_revision INTEGER NOT NULL,candidate_intent_hash TEXT NOT NULL,
          check_fingerprint TEXT NOT NULL,contract_fingerprint TEXT NOT NULL,
          configuration_sha256 TEXT NOT NULL DEFAULT '',grants_sha256 TEXT NOT NULL DEFAULT '',passed INTEGER NOT NULL,
          evidence_json TEXT NOT NULL,created_at REAL NOT NULL);
        CREATE INDEX IF NOT EXISTS source_runtime_checks_scope
          ON source_runtime_checks(tenant_id,project_id,client_id,connection_id,created_at DESC);
        CREATE TABLE IF NOT EXISTS source_runtime_deployments(
          id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,project_id TEXT NOT NULL,client_id TEXT NOT NULL,
          integration_id TEXT NOT NULL,connection_id TEXT NOT NULL,repair_plan_id TEXT NOT NULL,
          action TEXT NOT NULL,from_runtime_id TEXT NOT NULL,to_runtime_id TEXT NOT NULL,
          expected_revision INTEGER NOT NULL,resulting_revision INTEGER NOT NULL,
          parent_deployment_id TEXT NOT NULL DEFAULT '',verification_id TEXT NOT NULL DEFAULT '',
          created_at REAL NOT NULL,UNIQUE(tenant_id,repair_plan_id));
        CREATE INDEX IF NOT EXISTS source_runtime_deployments_scope
          ON source_runtime_deployments(tenant_id,project_id,client_id,connection_id,created_at DESC);
        CREATE INDEX IF NOT EXISTS source_mcp_pending ON source_mcp_requests(worker_id,state,created_at);
        """)
        if "error_detail" not in {column[1] for column in db.execute("PRAGMA table_info(source_runtimes)")}:
            try:
                db.execute("ALTER TABLE source_runtimes ADD COLUMN error_detail TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
        if "capacity_held" not in {column[1] for column in db.execute("PRAGMA table_info(source_runtimes)")}:
            db.execute("ALTER TABLE source_runtimes ADD COLUMN capacity_held INTEGER NOT NULL DEFAULT 0")
        # One-time hold for runtimes already in needs_attention; independent of column creation
        # because an earlier version added the column and legacy observations cleared it.
        db.execute("CREATE TABLE IF NOT EXISTS source_runtime_migrations(name TEXT PRIMARY KEY,applied_at REAL NOT NULL)")
        if not db.execute("SELECT 1 FROM source_runtime_migrations WHERE name='capacity_held_v1'").fetchone():
            outer = db.in_transaction
            db.execute("INSERT OR IGNORE INTO source_runtime_migrations VALUES('capacity_held_v1',?)", (time.time(),))
            db.execute("UPDATE source_runtimes SET capacity_held=1 WHERE state='needs_attention'")
            if not outer:
                db.commit()
        check_columns = {column[1] for column in db.execute("PRAGMA table_info(source_runtime_checks)")}
        for name in ("configuration_sha256", "grants_sha256"):
            if name not in check_columns:
                db.execute(f"ALTER TABLE source_runtime_checks ADD COLUMN {name} TEXT NOT NULL DEFAULT ''")

    def _row(self, db, runtime_id, *, project_id=None, client_id=None):
        row = db.execute("SELECT * FROM source_runtimes WHERE id=? AND tenant_id=?", (runtime_id, self.tenant_id)).fetchone()
        if row is None or (project_id is not None and row["project_id"] != project_id) or (client_id is not None and row["client_id"] != client_id):
            raise PlatformNotFoundError("Private runtime was not found in this connection's project.")
        return dict(row)

    def get(self, runtime_id, *, project_id=None, client_id=None):
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db, runtime_id, project_id=project_id, client_id=client_id)
        return {key: row[key] for key in ("id", "project_id", "worker_id", "build_id", "intent_hash", "state", "error_code", "error_detail", "observed_at")} | {
            "error_detail_is_untrusted": True,
            "intent": json.loads(row["intent_json"]), "endpoint_url": "managed-source://" + runtime_id,
            "installed": False, "functional_verification": "separate_integration_probe_required",
            "limitations": ["External access, when approved, uses the pinned public HTTP broker; credential references remain unsupported.",
                            "Finite HTTP or stdio MCP only; server push and client sampling are unsupported."]}

    def list(self,*,project_id,client_id):
        with self.store.connection() as db:
            self.schema(db)
            rows=db.execute('SELECT id,build_id,worker_id,state,intent_hash,observed_at FROM source_runtimes WHERE tenant_id=? AND project_id=? AND client_id=? ORDER BY created_at DESC LIMIT 50',(self.tenant_id,project_id,client_id)).fetchall()
            self._connection_schema(db)
            connections = db.execute("""SELECT c.id AS connection_id,c.integration_id,c.revision,c.enabled,r.id AS runtime_id
                FROM platform_integration_connections c JOIN source_runtimes r
                ON c.tenant_id=r.tenant_id AND c.project_id=r.project_id AND c.endpoint_url='managed-source://'||r.id
                WHERE r.tenant_id=? AND r.project_id=? AND r.client_id=? AND c.origin_kind='managed_source'
                ORDER BY c.id LIMIT 101""", (self.tenant_id,project_id,client_id)).fetchall()
        return {'items':[dict(row) for row in rows],'project_id':project_id,
                'connections':[dict(row) for row in connections[:100]],'connections_truncated':len(connections)>100}

    def report_capabilities(self, identity, report):
        caps = SourceRuntimeWorkerCapabilities.model_validate(report)
        if caps.worker_id != identity["id"] or abs(time.time() - caps.observed_at) > 60:
            raise PlatformValidationError("Private runtime capability identity or time is invalid.")
        with self.store.connection() as db, db:
            self.schema(db); self.builds._worker(db, identity)
            db.execute("INSERT INTO source_runtime_capabilities VALUES(?,?,?,?) ON CONFLICT(worker_id) DO UPDATE SET report_json=excluded.report_json,received_at=excluded.received_at",
                       (identity["id"], self.tenant_id, canonical_json(caps), time.time()))
        return {"recorded": True}

    def _capacity(self, db, intent):
        project = db.execute("SELECT 1 FROM tenant_projects WHERE tenant_id=? AND project_id=? AND status='active'", (self.tenant_id, intent.build_intent.project_id)).fetchone()
        if not project:
            raise PlatformNotFoundError("The runtime project is no longer active in this tenant.")
        self.builds._worker(db, {"id": intent.build_intent.worker_id, "tenant_id": self.tenant_id})
        row = db.execute("SELECT * FROM source_runtime_capabilities WHERE worker_id=? AND tenant_id=?", (intent.build_intent.worker_id, self.tenant_id)).fetchone()
        if not row or time.time() - row["received_at"] > 45:
            raise PlatformConflictError("No fresh private runtime capabilities are available.")
        caps = effective_runtime_caps(db, self.tenant_id, SourceRuntimeWorkerCapabilities.model_validate_json(row["report_json"]))
        build = intent.build_intent
        if intent.egress_profile == "brokered_http" and (os.getenv("LYNEWRIGHT_SOURCE_BROKER_ENABLED") != "1" or not caps.brokered_http
                or caps.broker_recipe_sha256 != intent.broker_recipe_sha256 or intent.broker_recipe_sha256 != BROKER_RECIPE_SHA256
                or (intent.companions and not caps.companion_services)):
            raise PlatformConflictError("The approved public HTTP/companion broker is not enabled and available on this worker.")
        if any(c.memory_bytes > caps.max_memory_bytes or c.cpu_millis > caps.max_cpu_millis or c.pids > caps.max_pids for c in intent.companions):
            raise PlatformConflictError("A companion exceeds this worker's per-container limits (Settings > Resource limits).")
        if any(c.max_image_bytes > caps.max_companion_image_bytes for c in intent.companions):
            raise PlatformConflictError("A companion image bound exceeds the companion image size limit (Settings > Resource limits).")
        if not (caps.private_mcp_enabled and caps.rootless_podman and caps.cgroup_v2 and caps.network_isolated
                and caps.transport_recipe_sha256 == intent.transport_recipe_sha256 == TRANSPORT_RECIPE_SHA256
                and build.target_platform in caps.platforms and build.transport in caps.transports
                and intent.memory_bytes <= caps.max_memory_bytes and intent.cpu_millis <= caps.max_cpu_millis and intent.pids <= caps.max_pids):
            raise PlatformConflictError("Private runtime capabilities do not match the exact requested deployment.")
        rows = db.execute("SELECT intent_json FROM source_runtimes WHERE worker_id=? AND id<>? AND (state IN ('starting','running') OR (state='needs_attention' AND capacity_held=1))", (caps.worker_id, intent.runtime_id)).fetchall()
        if len(rows) >= caps.max_runtimes or sum(SourceRuntimeIntent.model_validate_json(row[0]).reserved_memory_bytes for row in rows) + intent.reserved_memory_bytes > caps.max_total_memory_bytes:
            raise PlatformConflictError("Private runtime capacity is exhausted, including uncertain deployments.")

    def prepare(self, build_id, *, project_id, client_id, environment=None, hosting=None):
        build = self.builds.get(build_id, project_id=project_id, client_id=client_id)
        if build["state"] != "built":
            raise PlatformConflictError("A verified completed source build is required before runtime preparation.")
        hosting = dict(hosting or {})
        if set(hosting) - {"egress_profile", "network", "companions", "memory_bytes", "cpu_millis", "pids"}:
            raise PlatformValidationError("Unsupported hosting fields.")
        intent = SourceRuntimeIntent.model_validate({**hosting, "runtime_id": "srt_" + uuid.uuid4().hex,
            "build_intent": build["intent"], "build_intent_sha256": build["intent_hash"],
            "image_id": build["result"]["output_image_id"], "transport_recipe_sha256": TRANSPORT_RECIPE_SHA256,
            "environment": environment or {}, "broker_recipe_sha256": BROKER_RECIPE_SHA256 if hosting.get("egress_profile") == "brokered_http" else ""})
        from app.services.mcp_human_approval import approval_open_seconds, approval_use_seconds
        now = time.time()
        with self.store.connection() as db, db:
            self.schema(db); db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE source_runtimes SET state='cancelled',error_code='approval_expired' WHERE tenant_id=? AND state='awaiting_approval' AND expires_at<?", (self.tenant_id, now))
            self._capacity(db, intent)
            prior = db.execute("SELECT id FROM source_runtimes WHERE tenant_id=? AND build_id=? AND state NOT IN ('stopped','cancelled','failed')", (self.tenant_id, build_id)).fetchone()
            if prior:
                raise PlatformConflictError("This build already has a runtime; inspect it before preparing another.")
            if db.execute("SELECT COUNT(*) FROM source_runtimes WHERE tenant_id=? AND state='awaiting_approval'", (self.tenant_id,)).fetchone()[0] >= 16:
                raise PlatformConflictError("This tenant has too many pending runtime approvals.")
            encoded = canonical_json(intent)
            db.execute("INSERT INTO source_runtimes(id,tenant_id,project_id,client_id,worker_id,build_id,intent_json,intent_hash,state,created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,'awaiting_approval',?,?)",
                       (intent.runtime_id, self.tenant_id, project_id, client_id, intent.build_intent.worker_id, build_id, encoded,
                        hashlib.sha256(encoded.encode()).hexdigest(), now, now + approval_open_seconds() + approval_use_seconds()))
        return self.get(intent.runtime_id, project_id=project_id, client_id=client_id)

    def approve(self, runtime_id, *, project_id, client_id=None, intent_hash, actor):
        with self.store.connection() as db, db:
            self.schema(db); db.execute("BEGIN IMMEDIATE")
            row = self._row(db, runtime_id, project_id=project_id, client_id=client_id)
            if row["state"] != "awaiting_approval" or row["intent_hash"] != intent_hash or row["expires_at"] < time.time():
                raise PlatformConflictError("Runtime approval is expired or differs from the pending intent.")
            intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
            self._capacity(db, intent)
            db.execute("INSERT INTO source_runtime_approvals VALUES(?,?,?,?)", (runtime_id, intent_hash, actor, time.time()))
            db.execute("UPDATE source_runtimes SET state='queued' WHERE id=?", (runtime_id,))
        return self.get(runtime_id, project_id=project_id, client_id=client_id)

    def stop(self, runtime_id, *, project_id, client_id=None):
        with self.store.connection() as db, db:
            self.schema(db)
            row = self._row(db, runtime_id, project_id=project_id, client_id=client_id)
            state = "cancelled" if row["state"] in {"awaiting_approval", "queued"} else "stop_requested"
            db.execute("UPDATE source_runtimes SET state=? WHERE id=?", (state, runtime_id))
            db.execute("UPDATE source_mcp_requests SET state='expired',payload_json='{}',headers_json='{}' WHERE runtime_id=? AND state IN ('queued','executing')", (runtime_id,))
        return self.get(runtime_id, project_id=project_id, client_id=client_id)

    def claim(self, identity):
        with self.store.connection() as db, db:
            self.schema(db); self.builds._worker(db, identity)
            # Only a queued start changes anything; every other look is a plain read
            # and takes no write lock.
            listing = "SELECT * FROM source_runtimes WHERE tenant_id=? AND worker_id=? AND state IN ('queued','starting','running','stop_requested','needs_attention') ORDER BY created_at"
            rows = db.execute(listing, (self.tenant_id, identity["id"])).fetchall()
            if any(row["state"] == "queued" for row in rows):
                db.execute("BEGIN IMMEDIATE"); self.builds._worker(db, identity)
                rows = db.execute(listing, (self.tenant_id, identity["id"])).fetchall()
            result = []
            for raw in rows:
                row = dict(raw)
                if row["state"] == "queued":
                    if row["expires_at"] < time.time():
                        db.execute("UPDATE source_runtimes SET state='cancelled',error_code='approval_expired' WHERE id=?", (row["id"],)); continue
                    approval = db.execute("SELECT intent_hash FROM source_runtime_approvals WHERE runtime_id=?", (row["id"],)).fetchone()
                    if not approval or approval[0] != row["intent_hash"]:
                        raise PlatformConflictError("Private runtime has no exact approval.")
                    self._capacity(db, SourceRuntimeIntent.model_validate_json(row["intent_json"]))
                    row["lease_id"] = secrets.token_hex(24)
                    db.execute("UPDATE source_runtimes SET state='starting',lease_id=? WHERE id=?", (row["lease_id"], row["id"]))
                    row["state"] = "start"
                else:
                    row["state"] = "stop" if row["state"] == "stop_requested" else "observe"
                result.append({"intent": json.loads(row["intent_json"]), "intent_hash": row["intent_hash"], "lease_id": row["lease_id"], "action": row["state"]})
        return result

    def observe(self, identity, runtime_id, *, lease_id, state, image_id, error_code="", error_detail="", capacity_held=None):
        if state not in {"running", "stopped", "needs_attention", "failed"}:
            raise PlatformValidationError("Invalid private runtime observation.")
        if error_code and not re.fullmatch(r"[a-z][a-z0-9_]{0,79}", error_code):
            raise PlatformValidationError("Invalid private runtime error code.")
        if not isinstance(error_detail, str) or len(error_detail) > 8192:
            raise PlatformValidationError("Private runtime error details exceed the diagnostic limit.")
        from app.services.integration_file import IntegrationFileService
        from app.services.integration_errors import redact_diagnostic
        error_detail = IntegrationFileService.redact_untrusted_text(redact_diagnostic(error_detail))[:8192]
        with self.store.connection() as db, db:
            self.schema(db); self.builds._worker(db, identity)
            row = self._row(db, runtime_id)
            intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
            if row["worker_id"] != identity["id"] or row["lease_id"] != lease_id or image_id != intent.image_id:
                raise PlatformConflictError("Runtime observation is outside this worker assignment.")
            if row["state"] not in {"starting", "running", "stop_requested", "needs_attention"} or (row["state"] == "stop_requested" and state != "stopped"):
                raise PlatformConflictError("Runtime changed before its observation was committed.")
            failure = error_code or (row["error_code"] if state in {"failed", "needs_attention"} else "")
            detail = error_detail or (row["error_detail"] if state in {"failed", "needs_attention"} else "")
            if state == "running":
                held = 1
            elif state in {"stopped", "failed"}:
                held = 0
            elif capacity_held is None:
                # Legacy workers never report capacity; only an explicit release frees a hold.
                held = 1
            else:
                held = int(bool(capacity_held))
            db.execute("UPDATE source_runtimes SET state=?,observed_at=?,error_code=?,error_detail=?,capacity_held=? WHERE id=?",
                       (state, time.time(), failure, detail, held, runtime_id))
        return {"recorded": True}

    def check_lease(self, identity, runtime_id, *, lease_id):
        with self.store.connection() as db:
            self.schema(db)
            self.builds._worker(db, identity)
            row = self._row(db, runtime_id)
            approval = db.execute("SELECT intent_hash FROM source_runtime_approvals WHERE runtime_id=?", (runtime_id,)).fetchone()
            worker = db.execute("SELECT enabled FROM deployment_workers WHERE id=? AND tenant_id=?", (identity["id"], self.tenant_id)).fetchone()
        if not worker or not worker["enabled"] or row["worker_id"] != identity["id"]:
            return {"active": False, "terminal": True, "reason": "worker_revoked"}
        if row["state"] in {"stop_requested", "stopped", "cancelled", "failed"}:
            return {"active": False, "terminal": True, "reason": row["state"]}
        if row["lease_id"] != lease_id:
            return {"active": False, "terminal": True, "reason": "lease_changed"}
        intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
        current_hash = hashlib.sha256(canonical_json(intent).encode()).hexdigest()
        if current_hash != row["intent_hash"] or not approval or approval[0] != row["intent_hash"]:
            return {"active": False, "terminal": False, "reason": "approval_changed", "intent_hash": row["intent_hash"]}
        if row["state"] not in {"starting", "running", "needs_attention"}:
            return {"active": False, "terminal": False, "reason": "runtime_not_admitted", "intent_hash": row["intent_hash"]}
        if row["state"] == "needs_attention" and row["error_code"] not in _RECOVERABLE_ATTENTION_CODES:
            return {"active": False, "terminal": False, "reason": "not_recoverable", "intent_hash": row["intent_hash"]}
        return {"active": True, "terminal": False, "reason": "", "intent_hash": row["intent_hash"], "image_id": intent.image_id}

    def lease(self, identity, runtime_id, *, lease_id):
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db,runtime_id)
            worker = db.execute("SELECT enabled FROM deployment_workers WHERE id=? AND tenant_id=?",
                                (identity.get("id"), self.tenant_id)).fetchone()
        if (identity.get("tenant_id") != self.tenant_id or not worker or not worker["enabled"]
                or row["worker_id"] != identity.get("id") or row["lease_id"] != lease_id
                or row["state"] not in {"starting","running"}):
            raise PlatformConflictError("Runtime deployment was stopped, revoked or reassigned.")
        return {"active":True}

    def require_connection(self, runtime_id, *, project_id, integration_id):
        with self.store.connection() as db:
            self.schema(db)
            row = self._row(db, runtime_id, project_id=project_id)
            self.builds._worker(db, {"id": row["worker_id"], "tenant_id": self.tenant_id})
            intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
            project = db.execute("SELECT 1 FROM tenant_projects WHERE tenant_id=? AND project_id=? AND status='active'", (self.tenant_id, project_id)).fetchone()
            approval = db.execute("SELECT intent_hash FROM source_runtime_approvals WHERE runtime_id=?", (runtime_id,)).fetchone()
        if (not project or row["state"] != "running" or row["observed_at"] < time.time() - 45 or intent.build_intent.integration_id != integration_id
                or not approval or approval[0] != row["intent_hash"]):
            raise PlatformConflictError("Private runtime is not approved, fresh, running and bound to this integration.")
        return row

    def session(self, runtime_id, *, project_id, client_id=None):
        from types import SimpleNamespace
        from app.services.integration_mcp import _MCPSession
        current = self.get(runtime_id, project_id=project_id, client_id=client_id)
        integration_id = current["intent"]["build_intent"]["integration_id"]
        self.require_connection(runtime_id, project_id=project_id, integration_id=integration_id)
        return _MCPSession(SimpleNamespace(connections=SimpleNamespace(store=self.store)),
            SimpleNamespace(tenant_id=self.tenant_id, project_id=project_id, integration_id=integration_id),
            {"origin_kind": "managed_source", "endpoint_url": current["endpoint_url"], "configuration": {}}, "")

    def discover(self, runtime_id, *, project_id, client_id=None):
        from app.services.integration_mcp import IntegrationMCPAdapter
        session = self.session(runtime_id, project_id=project_id, client_id=client_id)
        try:
            found = IntegrationMCPAdapter._discover(session)
        finally:
            session.close()
        current = self.get(runtime_id, project_id=project_id, client_id=client_id)
        value = {"format": "lynewright-integration/1", "id": current["intent"]["build_intent"]["integration_id"],
                 "name": "Managed source MCP " + runtime_id[-8:], "version": "1.0.0", "lynewright_version": "^0.1.0",
                 "runtime_kind": "mcp", "endpoint_url": current["endpoint_url"], "credentials": [],
                 "operations": [{"tool_name": tool["name"], "description": str(tool.get("description") or "")[:500], "enabled": False} for tool in found["tools"]]}
        return {"runtime": current, "protocol": found, "integration_file": value,
                "next_action": "Use source_runtimes.create_draft to retain this disabled declaration, perform an explicitly approved read-only functional probe, and request integration enablement. Protocol discovery alone does not prove useful operation."}

    def create_draft(self, runtime_id, *, project_id, client_id, actor):
        from app.services.integration_drafts import IntegrationDraftService
        from app.services.integration_management import IntegrationManagementService
        from app.services.integration_registry import IntegrationRegistry
        from app.services.integration_connections import ConnectionProfileService
        from app.services.integration_contributions import ContributionRegistry
        found = self.discover(runtime_id, project_id=project_id, client_id=client_id)
        registry = IntegrationRegistry(self.store, tenant_id=self.tenant_id)
        connections = ConnectionProfileService(self.store, tenant_id=self.tenant_id, registry=registry)
        management = IntegrationManagementService(registry, connections, ContributionRegistry(registry, connections=connections), actor_id=actor)
        service = IntegrationDraftService(management, project_id=project_id, actor_id=actor, store=self.store)
        with self.store.connection() as db:
            prior = db.execute("SELECT id FROM integration_drafts WHERE tenant_id=? AND project_id=? AND source_kind='managed_source' AND source_ref=? AND status<>'discarded' ORDER BY created_at DESC LIMIT 1", (self.tenant_id, project_id, found["runtime"]["endpoint_url"])).fetchone()
        if prior: return service.get(prior["id"])
        value = found["integration_file"]
        return service._insert("managed_source", found["runtime"]["endpoint_url"],
            "Protocol discovered. Functional probe and explicit integration approval are still required.", "", "integration_file", value,
            service._validate("integration_file", value), source_metadata={"source_runtime_id": runtime_id,
            "build_id": found["runtime"]["build_id"], "build_intent_sha256": found["runtime"]["intent"]["build_intent_sha256"],
            "runtime_intent_sha256": found["runtime"]["intent_hash"]})

    def probe_tool(self, runtime_id, *, project_id, integration_id, tool, arguments):
        self.require_connection(runtime_id, project_id=project_id, integration_id=integration_id)
        session = self.session(runtime_id, project_id=project_id)
        try:
            session.initialize()
            tools = session.rpc("tools/list", {}).get("tools", [])
            selected = next((t for t in tools if isinstance(t, dict) and t.get("name") == tool), {})
            from app.services.integration_mcp import IntegrationMCPAdapter
            annotations = IntegrationMCPAdapter._tool_metadata(selected,set())
            if annotations.get("read_only") is not True or annotations.get("destructive") is not False:
                raise PlatformOperationError("Managed source functional probes require live explicit read-only and non-destructive tool annotations.")
            result = session.rpc("tools/call", {"name": tool, "arguments": arguments})
            return {"value": result, "status_code": 200}
        finally:
            session.close()

    @staticmethod
    def _fingerprint(value):
        return hashlib.sha256(canonical_json(value).encode()).hexdigest()

    @staticmethod
    def _connection_schema(db):
        from app.services.integration_connections import ConnectionProfileService
        ConnectionProfileService.ensure_schema(db)
        ConnectionProfileService._migrate(db)

    def _deployment_context(self, db, integration_id, connection_id, *, project_id, client_id):
        self._connection_schema(db)
        from app.services.integration_connections import ConnectionProfileService
        row = db.execute(
            "SELECT * FROM platform_integration_connections WHERE tenant_id=? AND integration_id=? AND id=?",
            (self.tenant_id, integration_id, connection_id),
        ).fetchone()
        if row is None:
            raise PlatformNotFoundError("Managed source connection was not found in this project.")
        connection = ConnectionProfileService._public(row)
        if (connection["project_id"] != project_id or connection["origin_kind"] != "managed_source"
                or not connection["enabled"]):
            raise PlatformNotFoundError("Managed source connection was not found in this project.")
        active_match = re.fullmatch(r"managed-source://(srt_[a-f0-9]{32})", connection["endpoint_url"])
        if active_match is None:
            raise PlatformConflictError("The connection does not point to a managed source runtime.")
        active_id = active_match.group(1)
        active = self._row(db, active_id, project_id=project_id, client_id=client_id)
        return connection, active

    def _running_runtime(self, db, runtime, integration_id):
        intent = SourceRuntimeIntent.model_validate_json(runtime["intent_json"])
        approval = db.execute(
            "SELECT intent_hash FROM source_runtime_approvals WHERE runtime_id=?", (runtime["id"],),
        ).fetchone()
        if (runtime["state"] != "running" or runtime["observed_at"] < time.time() - 45
                or intent.build_intent.integration_id != integration_id
                or not approval or approval[0] != runtime["intent_hash"]):
            raise PlatformConflictError("Candidate and active source runtimes must be approved, fresh and running for this integration.")
        return intent

    def _live_tools(self, runtime_id, *, project_id, client_id):
        session = self.session(runtime_id, project_id=project_id, client_id=client_id)
        try:
            session.initialize()
            response = session.rpc("tools/list", {})
            tools = response.get("tools") if isinstance(response, dict) else None
            if (not isinstance(response, dict) or response.get("isError") is True
                    or not isinstance(tools, list) or len(tools) > 64):
                raise PlatformOperationError("MCP tool discovery did not return a bounded tool list.")
            result = {}
            for tool in tools:
                if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not tool["name"]:
                    raise PlatformOperationError("MCP tool discovery returned an invalid tool declaration.")
                schema = tool.get("inputSchema") if isinstance(tool.get("inputSchema"), dict) else {"type": "object"}
                annotations = tool.get("annotations") if isinstance(tool.get("annotations"), dict) else {}
                read_only = annotations.get("readOnlyHint", tool.get("readOnlyHint"))
                destructive = annotations.get("destructiveHint", tool.get("destructiveHint"))
                if read_only is True and destructive is None:
                    destructive = False
                if tool["name"] in result:
                    raise PlatformOperationError("MCP tool discovery returned duplicate tool names.")
                result[tool["name"]] = {
                    "name": tool["name"], "input_schema": schema,
                    "read_only": read_only if isinstance(read_only, bool) else None,
                    "destructive": destructive if isinstance(destructive, bool) else None,
                }
            if len(canonical_json(result).encode()) > 64_000:
                raise PlatformOperationError("MCP tool schemas exceed the functional-check metadata limit.")
            return result
        finally:
            session.close()

    @staticmethod
    def _approved_tools(connection):
        config = connection.get("configuration") if isinstance(connection.get("configuration"), dict) else {}
        mcp = config.get("mcp") if isinstance(config.get("mcp"), dict) else {}
        values = mcp.get("approved_tools")
        if (not isinstance(values, list) or not values or len(values) > 32
                or any(not isinstance(value, str) or not value for value in values)
                or len(set(values)) != len(values)):
            raise PlatformConflictError("The managed source connection has no bounded approved MCP tool set.")
        return set(values)

    @classmethod
    def _check_specs(cls, checks):
        if not isinstance(checks, list) or not 1 <= len(checks) <= 3:
            raise PlatformValidationError("Provide one to three version 1 functional checks.")
        normalized = []
        for check in checks:
            if (not isinstance(check, dict) or set(check) != {"version", "tool_name", "arguments", "assertions"}
                    or check.get("version") != 1 or not isinstance(check.get("tool_name"), str)
                    or not check["tool_name"] or len(check["tool_name"]) > 200
                    or not isinstance(check.get("arguments"), dict)
                    or not isinstance(check.get("assertions"), list)
                    or not 1 <= len(check["assertions"]) <= 8):
                raise PlatformValidationError("A version 1 check requires a tool name, object arguments and one to eight assertions.")
            assertions = []
            for assertion in check["assertions"]:
                if (not isinstance(assertion, dict) or set(assertion) != {"path", "equals"}
                        or not isinstance(assertion.get("path"), str) or len(assertion["path"]) > 512
                        or (assertion["path"] and not assertion["path"].startswith("/"))):
                    raise PlatformValidationError("Assertions require a JSON pointer path and an equals value.")
                if re.search(r"~(?![01])", assertion["path"]):
                    raise PlatformValidationError("Assertion paths must use valid JSON pointer escapes.")
                assertions.append({"path": assertion["path"], "equals": assertion["equals"]})
            normalized.append({"version": 1, "tool_name": check["tool_name"],
                               "arguments": check["arguments"], "assertions": assertions})
        try:
            if len(canonical_json(normalized).encode()) > 16_000:
                raise PlatformValidationError("Functional check inputs exceed 16 KiB.")
        except (TypeError, ValueError) as exc:
            raise PlatformValidationError("Functional check inputs must be finite JSON values.") from exc
        return normalized

    def check_preview(self, runtime_id, *, integration_id, connection_id, project_id, client_id, checks):
        checks = self._check_specs(checks)
        with self.store.connection() as db:
            self.schema(db)
            connection, active = self._deployment_context(
                db, integration_id, connection_id, project_id=project_id, client_id=client_id,
            )
            candidate = self._row(db, runtime_id, project_id=project_id, client_id=client_id)
            if candidate["id"] == active["id"]:
                raise PlatformConflictError("The active runtime cannot be verified as its own candidate.")
            active_intent = self._running_runtime(db, active, integration_id)
            candidate_intent = self._running_runtime(db, candidate, integration_id)
            approved = self._approved_tools(connection)
            configuration_sha256, grants_sha256 = self._connection_hashes(db, connection, integration_id)
        baseline = self._live_tools(active["id"], project_id=project_id, client_id=client_id)
        proposed = self._live_tools(candidate["id"], project_id=project_id, client_id=client_id)
        contract = {name: baseline.get(name) for name in sorted(approved)}
        contract_matches = all(
            baseline.get(name) == proposed.get(name)
            and baseline.get(name, {}).get("read_only") is True
            and baseline.get(name, {}).get("destructive") is False
            for name in approved
        )
        check_fingerprint = self._fingerprint({
            "version": 1, "runtime_id": runtime_id, "integration_id": integration_id,
            "connection_id": connection_id, "checks": checks,
        })
        contract_fingerprint = self._fingerprint(contract)
        allowed = all(check["tool_name"] in approved and check["tool_name"] in proposed for check in checks)
        return {
            "runtime_id": runtime_id, "build_id": candidate["build_id"],
            "candidate_intent_hash": candidate["intent_hash"], "candidate_image_id": candidate_intent.image_id,
            "integration_id": integration_id, "connection_id": connection_id,
            "active_runtime_id": active["id"], "active_revision": int(connection["revision"]),
            "configuration_sha256": configuration_sha256, "grants_sha256": grants_sha256,
            "approved_tools": sorted(approved),
            "check_fingerprint": check_fingerprint, "contract_fingerprint": contract_fingerprint,
            "contract_matches": contract_matches, "checks_supported": allowed,
            "check_count": len(checks),
        }

    @staticmethod
    def _pointer(value, path):
        current = value
        if not path:
            return current
        for raw in path[1:].split("/"):
            segment = raw.replace("~1", "/").replace("~0", "~")
            if isinstance(current, dict) and segment in current:
                current = current[segment]
            elif isinstance(current, list) and segment.isdigit() and int(segment) < len(current):
                current = current[int(segment)]
            else:
                return _UNAVAILABLE
        return current

    def run_functional_checks(self, runtime_id, *, integration_id, connection_id, project_id, client_id, checks, expected_preview):
        checks = self._check_specs(checks)
        current = self.check_preview(
            runtime_id, integration_id=integration_id, connection_id=connection_id,
            project_id=project_id, client_id=client_id, checks=checks,
        )
        bound_fields = ("runtime_id", "candidate_intent_hash", "connection_id", "active_runtime_id",
                        "active_revision", "check_fingerprint", "contract_fingerprint", "contract_matches", "checks_supported",
                        "configuration_sha256", "grants_sha256", "approved_tools")
        if any(current.get(field) != expected_preview.get(field) for field in bound_fields):
            raise PlatformConflictError("The candidate, active revision, MCP contract or check changed after human review.")
        evidence = {"version": 1, "contract_matches": current["contract_matches"],
                    "contract_fingerprint": current["contract_fingerprint"],
                    "configuration_sha256": current["configuration_sha256"],
                    "grants_sha256": current["grants_sha256"], "checks": []}
        passed = bool(current["contract_matches"] and current["checks_supported"])
        if not current["contract_matches"] or not current["checks_supported"]:
            evidence["failure"] = "contract_mismatch" if not current["contract_matches"] else "check_tool_not_approved"
        else:
            with self.store.connection() as db:
                self.schema(db)
                connection, active = self._deployment_context(
                    db, integration_id, connection_id, project_id=project_id, client_id=client_id,
                )
                configuration_sha256, grants_sha256 = self._connection_hashes(db, connection, integration_id)
                if (active["id"] != current["active_runtime_id"]
                        or int(connection["revision"]) != current["active_revision"]
                        or configuration_sha256 != current["configuration_sha256"]
                        or grants_sha256 != current["grants_sha256"]):
                    raise PlatformConflictError("The active source revision, configuration or grants changed before functional checks.")
            active_tools = self._live_tools(current["active_runtime_id"], project_id=project_id, client_id=client_id)
            candidate_tools = self._live_tools(runtime_id, project_id=project_id, client_id=client_id)
            approved = set(current["approved_tools"])
            final_contract = {name: active_tools.get(name) for name in sorted(approved)}
            final_contract_matches = self._fingerprint(final_contract) == current["contract_fingerprint"] and all(
                active_tools.get(name) == candidate_tools.get(name)
                and active_tools.get(name, {}).get("read_only") is True
                and active_tools.get(name, {}).get("destructive") is False
                for name in approved
            )
            if not final_contract_matches:
                passed = False
                evidence["failure"] = "contract_changed_before_dispatch"
            else:
                from app.services.integration_operations import _schema_validation_error
                for check in checks:
                    tool = candidate_tools.get(check["tool_name"])
                    if (not tool or tool.get("read_only") is not True or tool.get("destructive") is not False
                            or active_tools.get(check["tool_name"]) != tool):
                        passed = False
                        evidence["checks"].append({"tool_name": check["tool_name"], "status": "contract_changed_before_dispatch",
                                                   "arguments_sha256": self._fingerprint(check["arguments"])})
                        continue
                    schema_error = _schema_validation_error(tool["input_schema"], check["arguments"])
                    if schema_error:
                        passed = False
                        evidence["checks"].append({"tool_name": check["tool_name"], "status": "invalid_arguments",
                                                   "arguments_sha256": self._fingerprint(check["arguments"])})
                        continue
                    result_evidence = {"tool_name": check["tool_name"], "arguments_sha256": self._fingerprint(check["arguments"]),
                                       "assertions": []}
                    try:
                        session = self.session(runtime_id, project_id=project_id, client_id=client_id)
                        try:
                            session.initialize()
                            response = session.rpc("tools/call", {"name": check["tool_name"], "arguments": check["arguments"]})
                        finally:
                            session.close()
                        response_bytes = canonical_json(response).encode()
                        result_evidence["response_sha256"] = hashlib.sha256(response_bytes).hexdigest()
                        structured = response.get("structuredContent") if isinstance(response, dict) else None
                        if not isinstance(response, dict) or response.get("isError") is True or not isinstance(structured, dict):
                            passed = False
                            result_evidence["status"] = "tool_error_or_unstructured_result"
                        else:
                            for assertion in check["assertions"]:
                                actual = self._pointer(structured, assertion["path"])
                                expected_json = canonical_json(assertion["equals"])
                                actual_json = None if actual is _UNAVAILABLE else canonical_json(actual)
                                matched = actual_json == expected_json
                                passed = passed and matched
                                result_evidence["assertions"].append({
                                    "path": assertion["path"], "matched": matched,
                                    "expected_sha256": hashlib.sha256(expected_json.encode()).hexdigest(),
                                    "actual_sha256": hashlib.sha256(actual_json.encode()).hexdigest() if actual_json is not None else "",
                                })
                            result_evidence["status"] = "passed" if all(item["matched"] for item in result_evidence["assertions"]) else "assertion_failed"
                    except Exception as exc:
                        passed = False
                        result_evidence["status"] = "call_failed"
                        result_evidence["error_code"] = type(exc).__name__
                    evidence["checks"].append(result_evidence)
        check_id = "sck_" + uuid.uuid4().hex
        now = time.time()
        with self.store.connection() as db, db:
            self.schema(db)
            count = db.execute("SELECT COUNT(*) FROM source_runtime_checks WHERE tenant_id=? AND project_id=?", (self.tenant_id, project_id)).fetchone()[0]
            if int(count) >= 1000:
                raise PlatformConflictError("This project has reached its retained functional-check evidence limit.")
            db.execute("""INSERT INTO source_runtime_checks
                (id,tenant_id,project_id,client_id,integration_id,connection_id,runtime_id,active_runtime_id,
                 active_revision,candidate_intent_hash,check_fingerprint,contract_fingerprint,
                 configuration_sha256,grants_sha256,passed,evidence_json,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (check_id, self.tenant_id, project_id, client_id, integration_id, connection_id, runtime_id,
                 current["active_runtime_id"], current["active_revision"], current["candidate_intent_hash"],
                 current["check_fingerprint"], current["contract_fingerprint"], current["configuration_sha256"],
                 current["grants_sha256"], int(passed),
                 canonical_json(evidence), now))
        return {"id": check_id, "passed": passed, "evidence": evidence, **current}

    def _connection_hashes(self, db, connection, integration_id):
        from app.services.extension_registry import ExtensionRegistry
        ExtensionRegistry.ensure_schema(db)
        integration = db.execute(
            "SELECT enabled,status,permission_mode,requested_capabilities_json,granted_capabilities_json,manifest_json,configuration_json "
            "FROM platform_extensions WHERE tenant_id=? AND id=?", (self.tenant_id, integration_id),
        ).fetchone()
        if integration is None:
            raise PlatformNotFoundError("Managed source integration was not found.")
        connection_config_hash = self._fingerprint({
            "configuration": connection["configuration"], "credential_refs": connection["credential_refs"],
            "metadata": connection["metadata"], "enabled": connection["enabled"],
        })
        grant_hash = self._fingerprint({
            "integration": [integration[key] for key in ("enabled", "status", "permission_mode", "requested_capabilities_json", "granted_capabilities_json", "manifest_json", "configuration_json")],
        })
        return connection_config_hash, grant_hash

    def promotion_snapshot(self, runtime_id, *, integration_id, connection_id, verification_id, project_id, client_id):
        from app.services.integration_connections import ConnectionProfileService
        with self.store.connection() as db:
            self.schema(db)
            connection, active = self._deployment_context(
                db, integration_id, connection_id, project_id=project_id, client_id=client_id,
            )
            candidate = self._row(db, runtime_id, project_id=project_id, client_id=client_id)
            candidate_intent = self._running_runtime(db, candidate, integration_id)
            self._running_runtime(db, active, integration_id)
            check = db.execute(
                "SELECT * FROM source_runtime_checks WHERE id=? AND tenant_id=? AND project_id=? AND client_id=?",
                (verification_id, self.tenant_id, project_id, client_id),
            ).fetchone()
            config_hash, grant_hash = self._connection_hashes(db, connection, integration_id)
            mismatches = ["verification_not_found"] if check is None else [
                name for name, matches in (
                    ("passed", bool(check["passed"])),
                    ("runtime_id", check["runtime_id"] == runtime_id),
                    ("integration_id", check["integration_id"] == integration_id),
                    ("connection_id", check["connection_id"] == connection_id),
                    ("active_runtime_id", check["active_runtime_id"] == active["id"]),
                    ("active_revision", int(check["active_revision"]) == int(connection["revision"])),
                    ("candidate_intent_hash", check["candidate_intent_hash"] == candidate["intent_hash"]),
                    ("configuration_sha256", check["configuration_sha256"] == config_hash),
                    ("grants_sha256", check["grants_sha256"] == grant_hash),
                ) if not matches
            ]
            if mismatches:
                raise PlatformConflictError(
                    "A passing functional check for this exact candidate and active revision is required; "
                    "mismatched bindings: " + ", ".join(mismatches) + "."
                )
            check_contract_fingerprint = str(check["contract_fingerprint"])
            active_runtime_id = active["id"]
            approved = self._approved_tools(connection)
            raw_connection = db.execute(
                "SELECT * FROM platform_integration_connections WHERE tenant_id=? AND integration_id=? AND id=?",
                (self.tenant_id, integration_id, connection_id),
            ).fetchone()
            value = {
                "integration_id": integration_id, "connection_id": connection_id,
                "expected_active_revision": int(connection["revision"]),
                "expected_active_fingerprint": self._fingerprint({
                    "tenant_id": self.tenant_id, "connection": dict(raw_connection),
                }),
                "previous_runtime_id": active["id"], "runtime_id": runtime_id,
                "candidate_build_id": candidate["build_id"], "candidate_intent_hash": candidate["intent_hash"],
                "candidate_image_id": candidate_intent.image_id, "verification_id": verification_id,
                "verification_fingerprint": self._fingerprint({
                    "id": check["id"], "check_fingerprint": check["check_fingerprint"],
                    "contract_fingerprint": check["contract_fingerprint"], "evidence_json": check["evidence_json"],
                    "configuration_sha256": check["configuration_sha256"],
                    "grants_sha256": check["grants_sha256"], "passed": int(check["passed"]),
                }), "contract_fingerprint": check_contract_fingerprint,
                "configuration_sha256": config_hash, "grants_sha256": grant_hash,
            }
        active_tools = self._live_tools(active_runtime_id, project_id=project_id, client_id=client_id)
        candidate_tools = self._live_tools(runtime_id, project_id=project_id, client_id=client_id)
        contract = {name: active_tools.get(name) for name in sorted(approved)}
        if (self._fingerprint(contract) != check_contract_fingerprint or any(
                active_tools.get(name) != candidate_tools.get(name)
                or active_tools.get(name, {}).get("read_only") is not True
                or active_tools.get(name, {}).get("destructive") is not False
                for name in approved)):
            raise PlatformConflictError("The candidate or active MCP contract changed after functional verification.")
        value["deployment_plan_fingerprint"] = self._fingerprint(value)
        return value

    def _apply_revision(self, *, plan_id, action, integration_id, connection_id, project_id, client_id,
                        from_runtime_id, to_runtime_id, expected_revision, expected_fingerprint,
                        expected_configuration_hash, expected_grants_hash,
                        verification_id="", expected_verification_fingerprint="", parent_deployment_id=""):
        from app.services.integration_connections import ConnectionProfileService
        with self.store.connection() as db:
            self.schema(db)
            self._connection_schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                prior = db.execute("SELECT * FROM source_runtime_deployments WHERE tenant_id=? AND repair_plan_id=?",
                                   (self.tenant_id, plan_id)).fetchone()
                if prior:
                    raise PlatformConflictError("This repair plan already committed a source revision; inspect its durable deployment record.")
                row = db.execute("SELECT * FROM platform_integration_connections WHERE tenant_id=? AND integration_id=? AND id=?",
                                 (self.tenant_id, integration_id, connection_id)).fetchone()
                if row is None:
                    raise PlatformNotFoundError("Managed source connection was not found.")
                connection = ConnectionProfileService._public(row)
                actual_fingerprint = self._fingerprint({"tenant_id": self.tenant_id, "connection": dict(row)})
                if (connection["project_id"] != project_id or connection["origin_kind"] != "managed_source"
                        or not connection["enabled"] or int(connection["revision"]) != int(expected_revision)
                        or actual_fingerprint != expected_fingerprint
                        or connection["endpoint_url"] != "managed-source://" + from_runtime_id):
                    raise PlatformConflictError("Active connection revision changed after approval; prepare and approve a new plan.")
                current = self._row(db, from_runtime_id, project_id=project_id, client_id=client_id)
                target = self._row(db, to_runtime_id, project_id=project_id, client_id=client_id)
                self._running_runtime(db, current, integration_id)
                self._running_runtime(db, target, integration_id)
                config_hash, grant_hash = self._connection_hashes(db, connection, integration_id)
                if config_hash != expected_configuration_hash or grant_hash != expected_grants_hash:
                    raise PlatformConflictError("Connection configuration or integration grants changed after approval.")
                if action == "promote":
                    check = db.execute(
                        "SELECT * FROM source_runtime_checks WHERE id=? AND tenant_id=? AND project_id=? AND client_id=?",
                        (verification_id, self.tenant_id, project_id, client_id),
                    ).fetchone()
                    if (check is None or not check["passed"] or check["runtime_id"] != to_runtime_id
                            or check["active_runtime_id"] != from_runtime_id
                            or int(check["active_revision"]) != int(expected_revision)):
                        raise PlatformConflictError("Functional verification is stale or does not match this promotion.")
                    check_fingerprint = self._fingerprint({
                        "id": check["id"], "check_fingerprint": check["check_fingerprint"],
                        "contract_fingerprint": check["contract_fingerprint"], "evidence_json": check["evidence_json"],
                        "configuration_sha256": check["configuration_sha256"],
                        "grants_sha256": check["grants_sha256"], "passed": int(check["passed"]),
                    })
                    if check_fingerprint != expected_verification_fingerprint:
                        raise PlatformConflictError("Functional verification evidence changed after approval.")
                else:
                    history = db.execute(
                        "SELECT * FROM source_runtime_deployments WHERE id=? AND tenant_id=? AND project_id=? AND client_id=?",
                        (parent_deployment_id, self.tenant_id, project_id, client_id),
                    ).fetchone()
                    if (history is None or history["action"] != "promote" or history["connection_id"] != connection_id
                            or history["integration_id"] != integration_id or history["to_runtime_id"] != from_runtime_id
                            or history["from_runtime_id"] != to_runtime_id):
                        raise PlatformConflictError("Rollback target is not the known previous revision of this active deployment.")
                    check_fingerprint = ""
                cursor = db.execute(
                    "UPDATE platform_integration_connections SET endpoint_url=?,revision=revision+1,updated_at=CURRENT_TIMESTAMP "
                    "WHERE tenant_id=? AND integration_id=? AND id=? AND revision=? AND endpoint_url=?",
                    ("managed-source://" + to_runtime_id, self.tenant_id, integration_id, connection_id,
                     int(expected_revision), "managed-source://" + from_runtime_id),
                )
                if cursor.rowcount != 1:
                    raise PlatformConflictError("Active connection changed during atomic promotion.")
                new_revision = int(expected_revision) + 1
                transition_id = "srd_" + uuid.uuid4().hex
                db.execute("""INSERT INTO source_runtime_deployments
                    (id,tenant_id,project_id,client_id,integration_id,connection_id,repair_plan_id,action,
                     from_runtime_id,to_runtime_id,expected_revision,resulting_revision,parent_deployment_id,
                     verification_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (transition_id, self.tenant_id, project_id, client_id, integration_id, connection_id, plan_id,
                     action, from_runtime_id, to_runtime_id, int(expected_revision), new_revision,
                     parent_deployment_id, verification_id, time.time()))
                db.commit()
                return {"deployment_id": transition_id, "action": action,
                        "from_runtime_id": from_runtime_id, "to_runtime_id": to_runtime_id,
                        "expected_revision": int(expected_revision), "resulting_revision": new_revision,
                        "verification_fingerprint": check_fingerprint,
                        "configuration_sha256": config_hash, "grants_sha256": grant_hash}
            except BaseException:
                if db.in_transaction:
                    db.rollback()
                raise

    def promote(self, *, plan_id, runtime_id, integration_id, connection_id, verification_id,
                project_id, client_id, expected_revision, expected_fingerprint, expected_plan_fingerprint):
        preview = self.promotion_snapshot(
            runtime_id, integration_id=integration_id, connection_id=connection_id,
            verification_id=verification_id, project_id=project_id, client_id=client_id,
        )
        if (preview["expected_active_revision"] != int(expected_revision)
                or preview["expected_active_fingerprint"] != expected_fingerprint
                or preview["deployment_plan_fingerprint"] != expected_plan_fingerprint):
            raise PlatformConflictError("Candidate, verification or active revision changed after approval.")
        return self._apply_revision(
            plan_id=plan_id, action="promote", integration_id=integration_id, connection_id=connection_id,
            project_id=project_id, client_id=client_id, from_runtime_id=preview["previous_runtime_id"],
            to_runtime_id=runtime_id, expected_revision=expected_revision,
            expected_fingerprint=expected_fingerprint,
            expected_configuration_hash=preview["configuration_sha256"],
            expected_grants_hash=preview["grants_sha256"], verification_id=verification_id,
            expected_verification_fingerprint=preview["verification_fingerprint"],
        )

    def rollback_snapshot(self, deployment_id, *, integration_id, connection_id, project_id, client_id):
        from app.services.integration_connections import ConnectionProfileService
        with self.store.connection() as db:
            self.schema(db)
            connection, active = self._deployment_context(
                db, integration_id, connection_id, project_id=project_id, client_id=client_id,
            )
            previous = db.execute(
                "SELECT * FROM source_runtime_deployments WHERE id=? AND tenant_id=? AND project_id=? AND client_id=?",
                (deployment_id, self.tenant_id, project_id, client_id),
            ).fetchone()
            if (previous is None or previous["action"] != "promote" or previous["integration_id"] != integration_id
                    or previous["connection_id"] != connection_id or previous["to_runtime_id"] != active["id"]):
                raise PlatformConflictError("Only the active source revision's retained previous runtime can be rolled back.")
            self._running_runtime(db, active, integration_id)
            target = self._row(db, previous["from_runtime_id"], project_id=project_id, client_id=client_id)
            self._running_runtime(db, target, integration_id)
            value = {
                "integration_id": integration_id, "connection_id": connection_id,
                "deployment_id": deployment_id, "expected_active_revision": int(connection["revision"]),
                "expected_active_fingerprint": self._fingerprint({
                    "tenant_id": self.tenant_id,
                    "connection": dict(db.execute(
                        "SELECT * FROM platform_integration_connections WHERE tenant_id=? AND integration_id=? AND id=?",
                        (self.tenant_id, integration_id, connection_id),
                    ).fetchone()),
                }), "runtime_id": target["id"], "previous_runtime_id": active["id"],
                "candidate_intent_hash": target["intent_hash"], "candidate_build_id": target["build_id"],
                "parent_deployment_id": deployment_id,
            }
            config_hash, grant_hash = self._connection_hashes(db, connection, integration_id)
            value["configuration_sha256"] = config_hash
            value["grants_sha256"] = grant_hash
        value["deployment_plan_fingerprint"] = self._fingerprint(value)
        return value

    def rollback(self, *, plan_id, integration_id, connection_id, deployment_id, project_id, client_id,
                 expected_revision, expected_fingerprint, runtime_id, expected_plan_fingerprint):
        preview = self.rollback_snapshot(
            deployment_id, integration_id=integration_id, connection_id=connection_id,
            project_id=project_id, client_id=client_id,
        )
        if (preview["expected_active_revision"] != int(expected_revision)
                or preview["expected_active_fingerprint"] != expected_fingerprint
                or preview["runtime_id"] != runtime_id
                or preview["deployment_plan_fingerprint"] != expected_plan_fingerprint):
            raise PlatformConflictError("Rollback target or active revision changed after approval.")
        return self._apply_revision(
            plan_id=plan_id, action="rollback", integration_id=integration_id, connection_id=connection_id,
            project_id=project_id, client_id=client_id, from_runtime_id=preview["previous_runtime_id"],
            to_runtime_id=runtime_id, expected_revision=expected_revision,
            expected_fingerprint=expected_fingerprint, expected_configuration_hash=preview["configuration_sha256"],
            expected_grants_hash=preview["grants_sha256"], parent_deployment_id=deployment_id,
        )

    def deployment_status(self, *, integration_id, connection_id, project_id, client_id):
        from app.services.integration_connections import ConnectionProfileService
        with self.store.connection() as db:
            self.schema(db)
            connection, active = self._deployment_context(
                db, integration_id, connection_id, project_id=project_id, client_id=client_id,
            )
            rows = db.execute(
                "SELECT id,repair_plan_id,action,from_runtime_id,to_runtime_id,expected_revision,resulting_revision,parent_deployment_id,verification_id,created_at "
                "FROM source_runtime_deployments WHERE tenant_id=? AND project_id=? AND client_id=? AND integration_id=? AND connection_id=? "
                "ORDER BY created_at DESC,id DESC LIMIT 50",
                (self.tenant_id, project_id, client_id, integration_id, connection_id),
            ).fetchall()
            checks = db.execute(
                "SELECT id,runtime_id,active_runtime_id,active_revision,candidate_intent_hash,check_fingerprint,contract_fingerprint,configuration_sha256,grants_sha256,passed,evidence_json,created_at "
                "FROM source_runtime_checks WHERE tenant_id=? AND project_id=? AND client_id=? AND integration_id=? AND connection_id=? "
                "ORDER BY created_at DESC,id DESC LIMIT 50",
                (self.tenant_id, project_id, client_id, integration_id, connection_id),
            ).fetchall()
            result = {"integration_id": integration_id, "connection_id": connection_id,
                      "project_id": project_id, "active_runtime_id": active["id"],
                      "active_revision": int(connection["revision"]), "history": [dict(row) for row in rows],
                      "checks": [{**dict(row), "passed": bool(row["passed"]),
                                  "evidence": json.loads(row["evidence_json"])} for row in checks]}
        return result

    def transition_for_plan(self, plan_id, *, project_id, client_id):
        with self.store.connection() as db:
            self.schema(db)
            row = db.execute(
                "SELECT * FROM source_runtime_deployments WHERE tenant_id=? AND project_id=? AND client_id=? AND repair_plan_id=?",
                (self.tenant_id, project_id, client_id, plan_id),
            ).fetchone()
        return dict(row) if row else None

    def forward(self, runtime_id, *, project_id, integration_id, payload, headers):
        row = self.require_connection(runtime_id, project_id=project_id, integration_id=integration_id)
        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            raise PlatformValidationError("Private MCP requires a finite JSON-RPC request or notification.")
        encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
        normalized = {str(k).lower(): str(v) for k, v in headers.items()}
        if len(encoded.encode()) > 64_000 or any(k not in {"accept", "content-type", "mcp-session-id", "mcp-protocol-version"} or len(v) > 512 or any(not 32 <= ord(c) <= 126 for c in v) for k,v in normalized.items()):
            raise PlatformValidationError("Private MCP request exceeds its data or header policy.")
        request_id = "smr_" + uuid.uuid4().hex
        now = time.time()
        with self.store.connection() as db, db:
            db.execute("BEGIN IMMEDIATE")
            fresh = self._row(db, runtime_id, project_id=project_id)
            self.builds._worker(db, {"id": fresh["worker_id"], "tenant_id": self.tenant_id})
            if fresh["state"] != "running" or fresh["observed_at"] < now - 45:
                raise PlatformConflictError("Private runtime stopped before its request was queued.")
            db.execute("DELETE FROM source_mcp_requests WHERE expires_at<? AND worker_id=?", (now - 30,row['worker_id']))
            count = db.execute("SELECT COUNT(*) FROM source_mcp_requests WHERE worker_id=? AND state IN ('queued','executing')", (row["worker_id"],)).fetchone()[0]
            local_count = db.execute("SELECT COUNT(*) FROM source_mcp_requests WHERE runtime_id=? AND state IN ('queued','executing')", (runtime_id,)).fetchone()[0]
            retained = db.execute("SELECT COUNT(*) FROM source_mcp_requests WHERE worker_id=?", (row["worker_id"],)).fetchone()[0]
            if count >= 16 or local_count >= 8 or retained >= 64:
                raise PlatformConflictError("Private MCP worker request capacity is exhausted.")
            db.execute("INSERT INTO source_mcp_requests(id,runtime_id,worker_id,state,payload_json,headers_json,created_at,expires_at) VALUES(?,?,?,'queued',?,?,?,?)",
                       (request_id, runtime_id, row["worker_id"], encoded, json.dumps(normalized), now, now + 20))
        from app.config import get_settings
        from app.services.work_watch import change_listener, signal_change
        signal_change(self.store)
        deadline = time.monotonic() + 20
        fallback = get_settings().relay_result_fallback_poll_seconds
        # Woken by the commit that stores the result; the fallback only bounds a missed wake-up.
        with change_listener(self.store) as changes:
            while time.monotonic() < deadline:
                mark = changes.mark()
                with self.store.connection() as db:
                    result = db.execute("SELECT state,response_json FROM source_mcp_requests WHERE id=?", (request_id,)).fetchone()
                    if not result or result["state"] == "expired":
                        break
                    if result["state"] == "completed":
                        response = json.loads(result["response_json"])
                        with db:
                            db.execute("DELETE FROM source_mcp_requests WHERE id=?", (request_id,))
                        raw = base64.b64decode(response["body_base64"], validate=True)
                        return {"status_code": response["status_code"], "headers": response["headers"], "content_type": response["headers"].get("content-type", ""), "body": raw}
                changes.wait(mark, min(fallback, max(0.0, deadline - time.monotonic())))
        with self.store.connection() as db, db:
            db.execute("UPDATE source_mcp_requests SET state='expired',payload_json='{}',headers_json='{}',response_json='{}' WHERE id=?", (request_id,))
        raise PlatformOperationError("Private MCP request timed out; it will not be replayed automatically.")

    def claim_request(self, identity):
        with self.store.connection() as db, db:
            self.schema(db); self.builds._worker(db, identity)
            # An idle relay look only reads: no write lock and no commit unless this
            # worker has a request to hand out or to expire.
            if not db.execute("SELECT 1 FROM source_mcp_requests WHERE worker_id=? AND (state='queued' OR (expires_at<? AND state<>'expired') OR expires_at<?) LIMIT 1",
                              (identity['id'], time.time(), time.time() - 30)).fetchone():
                return None
            db.execute("BEGIN IMMEDIATE"); self.builds._worker(db, identity)
            db.execute("DELETE FROM source_mcp_requests WHERE expires_at<? AND worker_id=?", (time.time() - 30,identity['id']))
            db.execute("UPDATE source_mcp_requests SET state='expired',payload_json='{}',headers_json='{}',response_json='{}' WHERE expires_at<? AND worker_id=? AND state<>'expired'", (time.time(),identity['id']))
            row = db.execute("SELECT q.* FROM source_mcp_requests q JOIN source_runtimes r ON r.id=q.runtime_id WHERE q.worker_id=? AND r.tenant_id=? AND r.state='running' AND q.state='queued' ORDER BY q.created_at LIMIT 1", (identity["id"], self.tenant_id)).fetchone()
            if row is None: return None
            lease = secrets.token_hex(24)
            db.execute("UPDATE source_mcp_requests SET state='executing',lease_id=?,payload_json='{}',headers_json='{}' WHERE id=?", (lease, row["id"]))
        return {"id": row["id"], "runtime_id": row["runtime_id"], "payload": json.loads(row["payload_json"]), "headers": json.loads(row["headers_json"]), "lease_id": lease}

    def complete_request(self, identity, request_id, *, lease_id, response):
        try:
            if set(response) != {"status_code", "headers", "body_base64"} or type(response["status_code"]) is not int or not 200 <= response["status_code"] <= 599:
                raise ValueError()
            if len(response["body_base64"]) > 2_796_204 or len(base64.b64decode(response["body_base64"], validate=True)) > 2_097_152:
                raise ValueError()
            if any(k not in {"content-type", "mcp-session-id"} or not isinstance(v, str) or len(v) > 512 or any(not 32 <= ord(c) <= 126 for c in v) for k,v in response["headers"].items()):
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise PlatformValidationError("Private MCP response is invalid or exceeds its bounds.") from exc
        with self.store.connection() as db, db:
            self.schema(db); self.builds._worker(db, identity)
            row = db.execute("SELECT q.* FROM source_mcp_requests q JOIN source_runtimes r ON r.id=q.runtime_id WHERE q.id=? AND r.tenant_id=? AND r.state='running'", (request_id, self.tenant_id)).fetchone()
            if not row or row["worker_id"] != identity["id"] or row["lease_id"] != lease_id or row["state"] != "executing" or row["expires_at"] < time.time():
                raise PlatformConflictError("Private MCP response lease expired or was replaced.")
            db.execute("UPDATE source_mcp_requests SET state='completed',response_json=? WHERE id=?", (json.dumps(response), request_id))
        from app.services.work_watch import signal_change
        signal_change(self.store)
        return {"recorded": True}
