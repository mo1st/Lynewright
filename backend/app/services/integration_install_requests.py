"""Recorded, scope-bound staging of exact signed catalogue artifacts.

This service never builds images, starts containers, grants permissions or enables
integrations. An interrupted effect is observable but is never replayed.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from typing import Any

from app.services.catalogue import CatalogueService
from app.services.catalogue_installation import CatalogueInstaller, installation_target_key
from app.services.platform_services import PlatformConflictError, PlatformNotFoundError, PlatformValidationError


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class IntegrationInstallRequests:
    def __init__(self, management: Any, *, project_id: str, client_id: str,
                 catalogue: CatalogueService | None = None) -> None:
        self.management = management
        self.store = management.store
        self.tenant_id = management.tenant_id
        self.project_id = project_id
        self.client_id = client_id
        self.catalogue = catalogue or CatalogueService()

    @staticmethod
    def _schema(db: Any) -> None:
        db.execute("""CREATE TABLE IF NOT EXISTS integration_install_requests (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, project_id TEXT NOT NULL,
            client_id TEXT NOT NULL, actor TEXT NOT NULL, integration_id TEXT NOT NULL,
            snapshot_json TEXT NOT NULL, summary_json TEXT NOT NULL,
            summary_hash TEXT NOT NULL, state TEXT NOT NULL,
            created_at REAL NOT NULL, expires_at REAL NOT NULL,
            started_at REAL, finished_at REAL, error_code TEXT, applied_by TEXT
        )""")
        # Claims follow the package-directory tenant boundary; legacy default
        # paths and claims retain their original keys.
        db.execute("""CREATE TABLE IF NOT EXISTS integration_install_targets (
            integration_id TEXT PRIMARY KEY, request_id TEXT NOT NULL
        )""")
        db.commit()

    def _scope(self) -> tuple[str, str, str]:
        return self.tenant_id, self.project_id, self.client_id

    def _row(self, db: Any, request_id: str) -> dict[str, Any]:
        row = db.execute("""SELECT * FROM integration_install_requests
            WHERE id=? AND tenant_id=? AND project_id=? AND client_id=?""",
            (request_id, *self._scope())).fetchone()
        if row is None:
            raise PlatformNotFoundError("Installation request was not found in this connection's project.")
        return dict(row)

    @staticmethod
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        state = row["state"]
        return {
            "request_id": row["id"], "project_id": row["project_id"],
            "state": state, "summary": json.loads(row["summary_json"]),
            "error_code": row.get("error_code"),
            "prepared_by": row["actor"], "applied_by": row.get("applied_by"),
            "created_at": row["created_at"], "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "summary_hash": row["summary_hash"], "expires_at": row["expires_at"],
            "runtime_readiness": "not_assessed", "ready_to_execute": False,
            "next_action": (
                "Configure and deploy the isolated runtime, review grants, then verify real operations before enabling."
                if state == "staged" else
                "Inspect this request and the integration with an administrator. Do not retry the installation with a new request."
                if state in {"installing", "needs_attention"} else
                "Review the exact summary and submit its hash to integrations.install."
            ),
        }

    def prepare(self, integration_id: str, version: str) -> dict[str, Any]:
        snapshot = self.catalogue.installation_snapshot(integration_id, version)
        entry = snapshot["entry"]
        self._require_isolation(entry)
        if entry.get("kind") not in {"package", "container"}:
            raise PlatformValidationError(
                "Assistant staging supports signed wheels and container declarations only. "
                "Declarative connection imports require the administrator's existing import flow."
            )
        installer = CatalogueInstaller(self.catalogue, self.management)
        installer._compatible(entry)
        installer._refuse_existing_install(entry)
        summary = {
            "integration_id": integration_id, "version": version, "kind": entry["kind"],
            "name": entry.get("name", integration_id), "licence": entry.get("licence"),
            "declared_limits": entry.get("limits", {}), "review": entry.get("review", {}),
            "source": f"catalogue:{integration_id}@{version}",
            "artifact_sha256": entry.get("sha256"),
            "image_digest": str(entry.get("source", "")).rsplit("@", 1)[-1]
                if entry["kind"] == "container" else None,
            "catalogue_serial": snapshot["serial"], "signing_key_id": snapshot["signing_key_id"],
            "catalogue_index_sha256": snapshot["index_sha256"],
            "declared_permissions": entry.get("permissions", {}),
            "operator_setup": entry.get("requires_operator_setup", []),
            "scope": "tenant integration registration and tenant-scoped package directory on this server",
            "effect": "Stage a verified wheel or register a pinned container declaration, disabled and without grants.",
            "runtime_deployed": False,
        }
        # Bind review to every signed entry field, even those not displayed.
        summary["entry_sha256"] = hashlib.sha256(_canonical(entry).encode("utf-8")).hexdigest()
        digest = hashlib.sha256(_canonical(summary).encode("utf-8")).hexdigest()
        now = time.time()
        request_id = "install_" + uuid.uuid4().hex
        with self.store.connection() as db:
            self._schema(db)
            db.execute("""INSERT INTO integration_install_requests
                (id,tenant_id,project_id,client_id,actor,integration_id,snapshot_json,
                 summary_json,summary_hash,state,created_at,expires_at)
                VALUES (?,?,?,?,?,?,?,?,?,'prepared',?,?)""",
                (request_id, *self._scope(), self.management.actor_id, integration_id,
                 _canonical(snapshot), _canonical(summary), digest, now, now + 600))
            db.commit()
        return self.get(request_id)

    @staticmethod
    def _require_isolation(entry: dict[str, Any]) -> None:
        if entry.get("kind") == "package" and os.getenv("LYNEWRIGHT_ALLOW_INPROCESS_PACKAGES", "").strip() == "1":
            raise PlatformValidationError("Assistant package staging requires isolated package execution; in-process packages are enabled on this server.")

    def get(self, request_id: str) -> dict[str, Any]:
        with self.store.connection() as db:
            self._schema(db)
            row = self._row(db, request_id)
        result = self._public(row)
        if row["state"] == "prepared" and time.time() > row["expires_at"]:
            result["state"] = "expired"
        return result

    def apply(self, request_id: str, summary_hash: str) -> dict[str, Any]:
        with self.store.connection() as db:
            self._schema(db)
            db.execute("BEGIN IMMEDIATE")
            try:
                row = self._row(db, request_id)
                if row["summary_hash"] != summary_hash:
                    raise PlatformConflictError("The installation summary hash does not match the reviewed request.")
                if row["state"] != "prepared":
                    db.commit()
                    return self._public(row)
                if time.time() > row["expires_at"]:
                    raise PlatformConflictError("Installation preview expired; prepare and review it again.")
                target_key = installation_target_key(self.tenant_id, row["integration_id"])
                target = db.execute("SELECT request_id FROM integration_install_targets WHERE integration_id=?",
                                    (target_key,)).fetchone()
                if target is not None:
                    raise PlatformConflictError("This integration already has an installation claim. Ask an administrator to inspect it.")
                db.execute("INSERT INTO integration_install_targets VALUES (?,?)", (target_key, request_id))
                db.execute("UPDATE integration_install_requests SET state='installing',started_at=?,applied_by=? WHERE id=?",
                           (time.time(), self.management.actor_id, request_id))
                db.commit()
            except BaseException:
                db.rollback()
                raise
        try:
            snapshot = json.loads(row["snapshot_json"])
            self._require_isolation(snapshot["entry"])
            CatalogueInstaller(self.catalogue, self.management).install(
                row["integration_id"], snapshot["entry"]["version"], expected_snapshot=snapshot,
                installation_request_id=request_id,
            )
            current = self.management.integrations.get(row["integration_id"])
            if current.get("enabled"):
                raise PlatformConflictError("Integration state changed during staging; administrator inspection is required.")
        except Exception as exc:
            self._finish(request_id, "needs_attention", type(exc).__name__)
            # Never expose download URLs, headers, local paths or exception
            # details through the assistant response. No automatic replay.
            return self.get(request_id)
        self._finish(request_id, "staged")
        return self.get(request_id)

    def _finish(self, request_id: str, state: str, error_code: str | None = None) -> None:
        with self.store.connection() as db:
            db.execute("""UPDATE integration_install_requests SET state=?,finished_at=?,error_code=?
                WHERE id=? AND tenant_id=? AND project_id=? AND client_id=? AND state='installing'""",
                (state, time.time(), error_code, request_id, *self._scope()))
            db.commit()
