"""Separately authenticated management MCP for registered user services."""
from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import http.client
import json
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from urllib.parse import urlsplit
from typing import Any

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from deployer.management_config import (
    ManagedService, ManagementClient, ManagementConfig, load_config, owned_file, token_digest,
)
from deployer.management_journal import ManagementJournal, canonical, expected_decision
from deployer.management_auth_lease import renew_expired_client
from deployer.management_release_staging import stage_bundle
from deployer.management_schema_observer import observe_schema
from deployer import management_candidate_launcher as candidate_launcher
from deployer import managed_ingress_activation as ingress_activation
from deployer.management_generation import GenerationHost, GenerationManager
from deployer.management_generation_snapshot import SnapshotManager
from deployer.management_generation_materialize import TargetStateMaterializer
from deployer.management_generation_launch import TargetGenerationLauncher
from deployer.management_generation_recovery import GenerationRecoveryManager
from deployer.management_full_profile import serialized_payload


class ManagementIdentity:
    def __init__(self, config_path: Path):
        self.path = config_path
        initial = load_config(self.path)
        self.installation_id = initial.installation_id
        self.audience = initial.audience

    def configuration(self) -> ManagementConfig:
        current = load_config(self.path)
        if (current.installation_id, current.audience) != (self.installation_id, self.audience):
            raise ValueError("Management installation or audience changed; restart required")
        return current

    def authenticate(self, token: str) -> tuple[ManagementConfig, ManagementClient]:
        if not re.fullmatch(r"lwm_[A-Za-z0-9_-]{43,128}", token):
            raise ValueError("Invalid management credential")
        current = self.configuration()
        digest = token_digest(token)
        now = time.time()
        for client in current.clients:
            if hmac.compare_digest(client.token_sha256, digest) and client.enabled:
                if client.expires_at > now:
                    return current, client
                renewed = renew_expired_client(self.path, current, client, now)
                if renewed is not None:
                    return current, renewed
        raise ValueError("Invalid management credential")

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            _, client = self.authenticate(token)
        except (ValueError, OSError):
            return None
        return AccessToken(token=token, client_id=client.id, scopes=["management:inspect"],
                           expires_at=client.expires_at, resource=self.audience)


class UserServiceInspector:
    """Read only the operator-pinned unit in this account's systemd user manager."""
    def inspect(self, service: ManagedService) -> dict:
        unit_path = Path.home() / ".config/systemd/user" / service.unit
        body = owned_file(unit_path, private=False, limit=65536)
        if hashlib.sha256(body).hexdigest() != service.unit_sha256:
            raise ValueError("Registered service ownership check failed")
        properties = "Id,FragmentPath,DropInPaths,Transient,NeedDaemonReload,LoadState,ActiveState,SubState,UnitFileState"
        result = subprocess.run(
            ["/usr/bin/systemctl", "--user", "show", service.unit, "--no-pager", "--property=" + properties],
            capture_output=True, timeout=5, check=True,
        )
        if len(result.stdout) > 16384:
            raise ValueError("Service status exceeds its size limit")
        values = dict(line.split("=", 1) for line in result.stdout.decode("utf-8").splitlines() if "=" in line)
        if (values.get("Id") != service.unit or values.get("FragmentPath") != str(unit_path)
                or values.get("DropInPaths") != "" or values.get("Transient") != "no"
                or values.get("NeedDaemonReload") != "no"):
            raise ValueError("Registered service ownership check failed")
        if hashlib.sha256(owned_file(unit_path, private=False, limit=65536)).hexdigest() != service.unit_sha256:
            raise ValueError("Registered service changed during inspection")
        return {"service_id": service.id, "ownership_verified": True, "unit_sha256": service.unit_sha256,
                **{key: values.get(key, "unknown") for key in ("LoadState", "ActiveState", "SubState", "UnitFileState")}}

    def restart(self, service: ManagedService) -> None:
        subprocess.run(["/usr/bin/systemctl", "--user", "restart", service.unit],
                       capture_output=True, timeout=30, check=True)

    def health(self, service: ManagedService) -> None:
        if service.health_port is None:
            return
        connection = http.client.HTTPConnection("127.0.0.1", service.health_port, timeout=3)
        try:
            connection.request("GET", "/health", headers={"Host": "127.0.0.1"})
            response = connection.getresponse()
            body = response.read(1025)
            if response.status != 200 or len(body) > 1024 or json.loads(body) != {"status": "ok"}:
                raise ValueError("Health unverified")
        except (OSError, ValueError, http.client.HTTPException):
            raise ValueError("Health unverified") from None
        finally:
            connection.close()


class RestartManager:
    def __init__(self, identity: ManagementIdentity, inspector: UserServiceInspector):
        self.identity, self.inspector = identity, inspector

    def journal(self, config: ManagementConfig) -> ManagementJournal:
        if config.approver_public_key is None:
            raise ValueError("Restart is not configured")
        path = self.identity.path.parent / "management-journal.sqlite3"
        if not path.exists():
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
            except FileExistsError:
                pass
        owned_file(path, private=True, limit=64 * 1024 * 1024)
        return ManagementJournal(path, allowed_services=frozenset(s.id for s in config.services),
                                 approver_key=bytes.fromhex(config.approver_public_key),
                                 installation_id=config.installation_id, audience=config.audience)

    def service(self, config: ManagementConfig, client: ManagementClient, service_id: str) -> ManagedService:
        service = next((s for s in config.services if s.id == service_id and s.id in client.services), None)
        if not client.restart or service is None or config.approver_public_key is None:
            raise ValueError("Service unavailable")
        return service

    @staticmethod
    def config_digest(service: ManagedService) -> str:
        return hashlib.sha256(canonical(service.model_dump())).hexdigest()

    def prepare(self, config: ManagementConfig, client: ManagementClient, service_id: str) -> dict:
        service = self.service(config, client, service_id)
        try:
            self.inspector.inspect(service)
        except (ValueError, OSError, subprocess.SubprocessError):
            raise ValueError("Service ownership unverified") from None
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "restart", "services": [service.id],
                  "release_digest": "sha256:" + "0" * 64, "rollback_digest": "sha256:" + "0" * 64,
                  "expected_version": "restart", "service_config_sha256": self.config_digest(service),
                  "installation_id": config.installation_id, "audience": config.audience,
                  "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300}
        return self.journal(config).create(client.id, intent) | {"service_configuration": service.model_dump()}

    def prepare_resolution(self, config: ManagementConfig, client: ManagementClient, parent_id: str) -> dict:
        journal = self.journal(config)
        parent = journal.get(client.id, parent_id)
        intent = parent["intent"]
        if intent.get("action") != "restart" or len(intent.get("services", [])) != 1 or not journal.no_effect_proven(client.id, parent_id):
            raise ValueError("No-effect proof unavailable")
        service = self.service(config, client, intent["services"][0])
        if intent.get("service_config_sha256") != self.config_digest(service):
            raise ValueError("Service configuration changed")
        resolution = {**intent, "id": secrets.token_hex(16), "action": "resolve_no_effect",
                      "parent_id": parent_id, "parent_digest": parent["digest"],
                      "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300}
        return journal.create(client.id, resolution) | {"service_configuration": service.model_dump()}

    def resolve(self, token: str, operation_id: str) -> dict:
        config, client = self.identity.authenticate(token)
        journal = self.journal(config)
        record = journal.get(client.id, operation_id)
        intent = record["intent"]
        if intent.get("action") != "resolve_no_effect" or len(intent.get("services", [])) != 1:
            raise ValueError("Resolution unavailable")
        service = self.service(config, client, intent["services"][0])
        if intent.get("service_config_sha256") != self.config_digest(service):
            raise ValueError("Service configuration changed")
        return journal.resolve_no_effect(client.id, operation_id)

    def execute(self, token: str, operation_id: str) -> dict:
        config, client = self.identity.authenticate(token)
        journal = self.journal(config)
        record = journal.get(client.id, operation_id)
        intent = record["intent"]
        if intent.get("action") != "restart" or len(intent.get("services", [])) != 1:
            raise ValueError("Operation unavailable")
        service = self.service(config, client, intent["services"][0])
        if intent.get("service_config_sha256") != self.config_digest(service):
            raise ValueError("Service configuration changed")
        try:
            self.inspector.inspect(service)
        except (ValueError, OSError, subprocess.SubprocessError):
            raise ValueError("Service ownership unverified") from None
        claimed = journal.claim(client.id, operation_id)
        if claimed["status"] != "executing":
            return claimed
        try:
            current, authenticated = self.identity.authenticate(token)
            current_service = self.service(current, authenticated, service.id)
            if (current.approver_public_key != config.approver_public_key
                    or self.config_digest(current_service) != intent["service_config_sha256"]
                    or intent["expires_at"] <= time.time()):
                raise ValueError("Authorization changed")
            self.inspector.inspect(current_service)
            journal.begin_restart_effect(client.id, operation_id)
            self.inspector.restart(current_service)
            status = self.inspector.inspect(current_service)
            if status.get("ActiveState") != "active" or status.get("SubState") != "running":
                raise ValueError("Health is not verified")
            if current_service.health_port is not None:
                self.inspector.health(current_service)
            return journal.finish_verified(client.id, operation_id, health_checked=current_service.health_port is not None)
        except (ValueError, OSError, subprocess.SubprocessError):
            return journal.mark_uncertain(client.id, operation_id)


class CandidateManager:
    def __init__(self, identity: ManagementIdentity, inspector: UserServiceInspector):
        self.identity = identity
        self.journals = RestartManager(identity, inspector)

    def service(self, config: ManagementConfig, client: ManagementClient, service_id: str) -> ManagedService:
        service = next((s for s in config.services if s.id == service_id and s.id in client.services), None)
        if not client.candidate_run or service is None or config.approver_public_key is None:
            raise ValueError("Service unavailable")
        return service

    @staticmethod
    def trust_digest(config: ManagementConfig) -> str:
        return hashlib.sha256(canonical({"approver": config.approver_public_key, "release": config.release_public_key,
                                         "builder": config.builder_public_key, "database_path": config.database_path})).hexdigest()

    def prepare(self, config: ManagementConfig, client: ManagementClient, service_id: str, candidate_id: str) -> dict:
        service = self.service(config, client, service_id)
        binding = candidate_launcher.candidate_binding(self.identity.path, candidate_id)
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "candidate_run", "services": [service.id],
                  "release_digest": binding["artifact_digest"], "rollback_digest": "sha256:" + "0" * 64,
                  "expected_version": "candidate", "service_config_sha256": RestartManager.config_digest(service),
                  "installation_id": config.installation_id, "audience": config.audience,
                  "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300,
                  "trust_sha256": self.trust_digest(config),
                  **{k: binding[k] for k in ("candidate_id", "image_id", "snapshot_sha256", "launch_sha256", "launcher_sha256", "bundle_id")}}
        return self.journals.journal(config).create(client.id, intent) | {"service_configuration": service.model_dump(),
                                                                         "candidate_policy": candidate_launcher.POLICY}

    def check(self, token: str, intent: dict) -> tuple[ManagementConfig, ManagementClient]:
        config, client = self.identity.authenticate(token)
        if intent.get("action") != "candidate_run" or len(intent.get("services", [])) != 1 or intent.get("actor") != client.id:
            raise ValueError("Candidate operation unavailable")
        service = self.service(config, client, intent["services"][0])
        binding = candidate_launcher.candidate_binding(self.identity.path, intent["candidate_id"])
        if (intent["expires_at"] <= time.time() or self.trust_digest(config) != intent["trust_sha256"]
                or RestartManager.config_digest(service) != intent["service_config_sha256"]
                or binding["artifact_digest"] != intent["release_digest"]
                or any(binding[k] != intent[k] for k in ("candidate_id", "image_id", "snapshot_sha256", "launch_sha256", "launcher_sha256", "bundle_id"))):
            raise ValueError("Candidate authorization or binding changed")
        return config, client

    def apply(self, token: str, operation_id: str) -> dict:
        config, client = self.identity.authenticate(token)
        journal = self.journals.journal(config)
        record = journal.get(client.id, operation_id)
        intent = record["intent"]
        self.check(token, intent)
        claimed = journal.claim(client.id, operation_id)
        if claimed["status"] != "executing":
            return claimed
        try:
            self.check(token, intent)
            expected = {"artifact_digest": intent["release_digest"], **{k: intent[k] for k in
                        ("candidate_id", "image_id", "snapshot_sha256", "launch_sha256", "launcher_sha256", "bundle_id")}}
            result = candidate_launcher.run_candidate(self.identity.path, intent["candidate_id"], expected=expected,
                                                      before_create=lambda: self.check(token, intent))
            if result["status"] not in {"verified_health", "failed"}:
                raise ValueError("Candidate outcome unavailable")
            return journal.finish_candidate(client.id, operation_id, result["status"])
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise


class FullStateCandidateManager:
    def __init__(self, identity: ManagementIdentity, inspector: UserServiceInspector):
        self.identity = identity
        self.journals = RestartManager(identity, inspector)

    def journal(self, config: ManagementConfig) -> ManagementJournal:
        return self.journals.journal(config)

    @staticmethod
    def trust_digest(config: ManagementConfig) -> str:
        return CandidateManager.trust_digest(config)

    def authorize(self, config: ManagementConfig, client: ManagementClient, services: list[str]) -> None:
        if (not client.full_state_validate or not client.generation_snapshot or not client.generation_fence or config.generation is None
                or not config.snapshot_stores or not set(services) <= set(client.services)):
            raise ValueError("Full-state validation unavailable")

    def _services(self, config: ManagementConfig, client: ManagementClient) -> list[str]:
        if config.generation is None:
            raise ValueError("Full-state validation unavailable")
        services = sorted(member.service_id for member in config.generation.members)
        self.authorize(config, client, services)
        return services

    @staticmethod
    def _service_digest(config: ManagementConfig, service_ids: list[str]) -> str:
        registered = {service.id: service for service in config.services}
        if any(service_id not in registered for service_id in service_ids):
            raise ValueError("Full-state validation unavailable")
        return hashlib.sha256(canonical([registered[service_id].model_dump() for service_id in service_ids])).hexdigest()

    def _release(self, config: ManagementConfig, bundle_id: str, *, require_existing: bool = False) -> tuple[dict, str, str]:
        staged = stage_bundle(self.identity.path, config, bundle_id, require_existing=require_existing)
        raw = owned_file(self.identity.path.parent / "release-staging" / (bundle_id + ".json"), private=True, limit=2 * 1024 * 1024)
        if hashlib.sha256(raw).hexdigest() != bundle_id:
            raise ValueError("Release bundle changed")
        bundle = json.loads(raw)
        artifact = base64.b64decode(bundle["artifact_base64"], validate=True)
        descriptor = json.loads(artifact)
        if (not isinstance(descriptor, dict) or set(descriptor) != {"protocol", "image_id"}
                or descriptor.get("protocol") != "lynewright.candidate-oci.v1"
                or not isinstance(descriptor.get("image_id"), str)
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", descriptor["image_id"])
                or canonical(descriptor) != artifact or "sha256:" + hashlib.sha256(artifact).hexdigest() != staged["artifact_digest"]):
            raise ValueError("Release bundle unavailable")
        return staged, descriptor["image_id"], staged["target_version"]

    @serialized_payload
    def prepare(self, config: ManagementConfig, client: ManagementClient, snapshot_id: str, bundle_id: str) -> dict:
        services = self._services(config, client)
        staged, image_id, version = self._release(config, bundle_id)
        from deployer.management_full_payload import build_full_payload
        payload, binding = build_full_payload(self.identity.path, snapshot_id, client.id)
        del payload
        policy = {**candidate_launcher.FULL_POLICY, "artifact_digest": staged["artifact_digest"],
                  "target_version": version, "image_id": image_id, "bundle_id": bundle_id}
        probe_sha = candidate_launcher._trusted_full_probe_sha()
        run_id = candidate_launcher.full_candidate_run_id(config.installation_id, snapshot_id, bundle_id)
        intent = {"id": secrets.token_hex(16), "actor": client.id, "action": "full_state_candidate",
                  "services": services, "release_digest": staged["artifact_digest"], "rollback_digest": "sha256:" + "0" * 64,
                  "expected_version": version, "service_config_sha256": self._service_digest(config, services),
                  "installation_id": config.installation_id, "audience": config.audience,
                  "nonce": secrets.token_hex(32), "expires_at": int(time.time()) + 300,
                  "snapshot_id": snapshot_id, "snapshot_digest": binding["snapshot_digest"],
                  "fence_id": binding["fence_id"], "fence_digest": binding["fence_digest"],
                  "snapshot_contract_sha256": binding["snapshot_contract_sha256"],
                  "snapshot_manifest_sha256": binding["snapshot_manifest_sha256"],
                  "payload_sha256": binding["payload_sha256"], "payload_bytes": binding["payload_bytes"],
                  "layout_sha256": binding["layout_sha256"], "baseline_image_id": binding["baseline_image_id"],
                  "bundle_id": bundle_id, "image_id": image_id, "run_id": run_id,
                  "launcher_sha256": candidate_launcher._LOADED_LAUNCHER_SHA256,
                  "payload_builder_sha256": binding["payload_builder_sha256"], "probe_sha256": probe_sha,
                  "policy_sha256": hashlib.sha256(canonical(policy)).hexdigest(),
                  "trust_sha256": self.trust_digest(config), "full_state_policy": policy}
        record = self.journal(config).create(client.id, intent)
        return record | {"service_configuration": [next(s for s in config.services if s.id == service_id).model_dump() for service_id in services],
                         "full_state_policy": policy, "cutover_authorized": False}

    def check(self, token: str, operation_id: str, intent: dict, *, status: str, require_existing: bool = False) -> tuple[ManagementConfig, ManagementClient]:
        config, client = self.identity.authenticate(token)
        services = self._services(config, client)
        journal = self.journal(config)
        record = journal.get(client.id, operation_id)
        if (record["status"] != status or record["intent"] != intent or intent.get("action") != "full_state_candidate"
                or hashlib.sha256(canonical(intent)).hexdigest() != record["digest"]
                or intent.get("actor") != client.id or intent["services"] != services
                or intent["service_config_sha256"] != self._service_digest(config, services)
                or intent["trust_sha256"] != self.trust_digest(config)):
            raise ValueError("Full-state authorization changed")
        if status in {"approved", "executing"}:
            journal.verify_approval(client.id, operation_id, status=status)
        staged, image_id, version = self._release(config, intent["bundle_id"], require_existing=require_existing)
        if (staged["artifact_digest"] != intent["release_digest"] or image_id != intent["image_id"]
                or version != intent["expected_version"]):
            raise ValueError("Full-state release changed")
        policy = {**candidate_launcher.FULL_POLICY, "artifact_digest": staged["artifact_digest"],
                  "target_version": version, "image_id": image_id, "bundle_id": intent["bundle_id"]}
        from deployer import management_full_payload
        if (hashlib.sha256(Path(candidate_launcher.__file__).read_bytes()).hexdigest() != intent["launcher_sha256"]
                or candidate_launcher._LOADED_LAUNCHER_SHA256 != intent["launcher_sha256"]
                or hashlib.sha256(Path(management_full_payload.__file__).read_bytes()).hexdigest() != intent["payload_builder_sha256"]
                or management_full_payload._LOADED_PAYLOAD_BUILDER_SHA256 != intent["payload_builder_sha256"]
                or candidate_launcher._trusted_full_probe_sha() != intent["probe_sha256"]
                or hashlib.sha256(canonical(policy)).hexdigest() != intent["policy_sha256"]
                or policy != intent["full_state_policy"]
                or candidate_launcher.full_candidate_run_id(config.installation_id, intent["snapshot_id"], intent["bundle_id"]) != intent["run_id"]):
            raise ValueError("Full-state execution profile changed")
        from deployer.management_full_payload import recheck_full_binding
        recheck_full_binding(self.identity.path, client.id, intent | {"cutover_authorized": False})
        return config, client

    def decide(self, token: str, operation_id: str, choice: str, signature_hex: str) -> dict:
        config, client = self.identity.authenticate(token)
        record = self.journal(config).get(client.id, operation_id)
        if record["intent"].get("action") != "full_state_candidate" or record["status"] != "pending":
            raise ValueError("Full-state decision unavailable")
        self.check(token, operation_id, record["intent"], status="pending")
        if choice not in {"approve", "refuse", "cancel"} or not re.fullmatch(r"[a-f0-9]{128}", signature_hex):
            raise ValueError("Invalid full-state decision")
        decision = expected_decision(record["intent"], record["digest"], choice)
        return self.journal(config).decide(client.id, operation_id, decision, bytes.fromhex(signature_hex)) | {"cutover_authorized": False}

    @staticmethod
    def _expected(intent: dict, operation_id: str) -> dict:
        return {**{key: intent[key] for key in ("run_id", "bundle_id", "image_id", "actor", "probe_sha256",
                "launcher_sha256", "payload_builder_sha256", "policy_sha256", "full_state_policy", "snapshot_id",
                "snapshot_digest", "fence_id", "fence_digest", "snapshot_contract_sha256", "snapshot_manifest_sha256",
                "payload_sha256", "payload_bytes", "layout_sha256", "baseline_image_id")},
                "artifact_digest": intent["release_digest"], "target_version": intent["expected_version"],
                "operation_id": operation_id}

    @serialized_payload
    def apply(self, token: str, operation_id: str) -> dict:
        config, client = self.identity.authenticate(token)
        record = self.journal(config).get(client.id, operation_id)
        intent = record["intent"]
        self.check(token, operation_id, intent, status="approved")
        from deployer.management_full_payload import require_host_memory_capacity
        require_host_memory_capacity()
        journal = self.journal(config)
        claimed = journal.claim(client.id, operation_id)
        if claimed["status"] != "executing":
            return claimed | {"cutover_authorized": False, "replay_forbidden": claimed["status"] == "uncertain"}
        try:
            self.check(token, operation_id, intent, status="executing")
            result = candidate_launcher.run_full_candidate(
                self.identity.path, intent["snapshot_id"], intent["bundle_id"], client.id,
                expected=self._expected(intent, operation_id), operation_id=operation_id,
                before_effect=lambda: self.check(token, operation_id, intent, status="executing"),
            )
            if result["status"] not in {"private_validated", "failed"} or result.get("cutover_authorized") is not False:
                raise ValueError("Full-state validation outcome unavailable")
            finished = journal.finish_full_state_candidate(client.id, operation_id, result["status"], result)
            return finished | {"run": candidate_launcher.read_full_candidate(self.identity.path, intent["run_id"]),
                               "cutover_authorized": False, "replay_forbidden": False}
        except BaseException:
            journal.mark_uncertain(client.id, operation_id)
            raise

    def get(self, config: ManagementConfig, client: ManagementClient, operation_id: str) -> dict:
        record = self.journal(config).get(client.id, operation_id)
        intent = record["intent"]
        if intent.get("action") != "full_state_candidate":
            raise ValueError("Full-state operation unavailable")
        services = self._services(config, client)
        if intent["services"] != services or intent["service_config_sha256"] != self._service_digest(config, services):
            raise ValueError("Full-state authorization changed")
        try:
            run = candidate_launcher.read_full_candidate(self.identity.path, intent["run_id"])
            if run["binding"].get("actor") != client.id or run["binding"].get("operation_id") != operation_id:
                raise ValueError("Full-state run unavailable")
        except (ValueError, OSError, sqlite3.Error):
            run = None
        return record | {"service_configuration": [next(s for s in config.services if s.id == service_id).model_dump() for service_id in services],
                         "full_state_policy": intent["full_state_policy"], "run": run,
                         "cutover_authorized": False, "replay_forbidden": record["status"] == "uncertain"}


def audit_logger(path: Path) -> logging.Logger:
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(fd)
    owned_file(path, private=True, limit=1048576)
    logger = logging.Logger("lynewright-management-audit")
    handler = RotatingFileHandler(path, maxBytes=1048576, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(message)s"))
    logger.addHandler(handler)
    return logger


def create_management_mcp(identity: ManagementIdentity, inspector: UserServiceInspector, audit: logging.Logger) -> FastMCP:
    audience = urlsplit(identity.audience)
    initial_config = identity.configuration()
    restart_tools_enabled = initial_config.approver_public_key is not None
    staging_tools_enabled = initial_config.release_public_key is not None
    schema_tool_enabled = initial_config.database_path is not None
    ingress_tools_enabled = initial_config.generation is not None and any(c.ingress_activate for c in initial_config.clients)
    target_materialization_tools_enabled = (initial_config.approver_public_key is not None
        and initial_config.generation is not None and initial_config.generation.profile == "managed-private-v1"
        and bool(initial_config.snapshot_stores) and any(c.generation_materialize for c in initial_config.clients))
    target_launch_tools_enabled = (target_materialization_tools_enabled
        and any(c.generation_launch for c in initial_config.clients))
    target_verify_tools_enabled = (target_launch_tools_enabled
        and any(c.generation_target_verify for c in initial_config.clients))
    cutover_tools_enabled = (target_verify_tools_enabled
        and any(c.generation_cutover for c in initial_config.clients))
    generation_recovery_tools_enabled = (initial_config.generation is not None
        and initial_config.generation.profile == "managed-private-v1"
        and initial_config.approver_public_key is not None
        and any(c.generation_target_retire or c.generation_source_resume for c in initial_config.clients))
    readiness_refresh_tools_enabled = (restart_tools_enabled and initial_config.generation is not None
        and initial_config.generation.profile == "managed-private-v1"
        and any(c.readiness_refresh for c in initial_config.clients))
    storage_attestation_tools_enabled = (restart_tools_enabled and initial_config.generation is not None
        and initial_config.generation.profile == 'managed-private-v1'
        and any(c.storage_identity_adopt for c in initial_config.clients))
    ingress_restart_tools_enabled = (readiness_refresh_tools_enabled
        and any(c.ingress_restart and c.readiness_refresh and c.generation_source_resume for c in initial_config.clients))
    annotations = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
    mcp = FastMCP(
        "Lynewright independent management", host="127.0.0.1", port=8789,
        instructions="Manage explicitly registered services. Restart and private candidate validation require separate signed human decisions; validation never authorizes release activation or rollback.",
        token_verifier=identity, stateless_http=True, json_response=True, max_request_body_size=16384,
        auth=AuthSettings(issuer_url=identity.audience.rsplit("/", 1)[0],
                          resource_server_url=identity.audience, validate_token_resource=True,
                          required_scopes=["management:inspect"]),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[audience.netloc, "127.0.0.1:8789"],
            allowed_origins=[identity.audience.rsplit("/", 1)[0]],
        ),
    )

    def actor():
        token = get_access_token()
        if token is None:
            raise ValueError("Management authentication required")
        # Recheck revocation and current grants at dispatch, not just transport entry.
        return identity.authenticate(token.token)

    @mcp.tool(name="management.context", annotations=annotations, structured_output=True)
    def context() -> dict[str, Any]:
        config, client = actor()
        audit.info("actor=%s action=context outcome=read", client.id)
        permissions = ["management:inspect"]
        if restart_tools_enabled and config.approver_public_key is not None:
            if client.restart:
                permissions.append("management:restart")
            if client.candidate_run:
                permissions.append("management:candidate:run")
            if (client.full_state_validate and client.generation_snapshot and client.generation_fence and config.generation is not None
                    and config.snapshot_stores and {m.service_id for m in config.generation.members} <= set(client.services)):
                permissions.append("management:full-state:validate")
            if (client.generation_fence and config.generation is not None
                    and {m.service_id for m in config.generation.members} <= set(client.services)):
                permissions.append("management:generation:fence")
                if client.generation_snapshot and config.snapshot_stores:
                    permissions.append("management:generation:snapshot")
                    if client.generation_materialize and config.generation.profile == "managed-private-v1":
                        permissions.append("management:generation:materialize")
                        if client.generation_launch:
                            permissions.append("management:generation:launch")
                            if client.generation_target_verify:
                                permissions.append("management:generation:target-verify")
                                if client.generation_cutover:
                                    permissions.append("management:generation:cutover")
                                    if client.generation_rollback:
                                        permissions.append("management:generation:rollback")
        if ingress_tools_enabled and client.ingress_activate and config.generation is not None:
            member = next((m for m in config.generation.members if m.role == "ingress"), None)
            if member is not None and member.service_id in client.services:
                permissions.append("management:ingress:activate")
        if config.generation is not None:
            registered = {member.service_id for member in config.generation.members}
            if (config.approver_public_key and config.generation.profile == "managed-private-v1"
                    and client.generation_target_retire and registered <= set(client.services)):
                permissions.append("management:generation:target-retire")
            if (config.approver_public_key and config.generation.profile == "managed-private-v1"
                    and client.generation_source_resume and registered <= set(client.services)):
                permissions.append("management:generation:source-resume")
            if (config.approver_public_key and config.generation.profile == "managed-private-v1"
                    and client.readiness_refresh
                    and registered <= set(client.services)):
                permissions.append("management:readiness:refresh")
            if (config.approver_public_key and config.generation.profile == 'managed-private-v1'
                    and client.storage_identity_adopt and registered <= set(client.services)):
                permissions.append('management:storage:attest')
            if (config.approver_public_key and config.generation.profile == "managed-private-v1"
                    and client.ingress_restart and client.readiness_refresh and client.generation_source_resume
                    and registered <= set(client.services)):
                permissions.append("management:ingress:restart")
        storage_protocol = (getattr(config.generation, 'storage_identity_protocol', None) or 'device-inode.v1') if config.generation else None
        return {"installation_id": config.installation_id, "client_id": client.id,
                "permissions": permissions, "services": sorted(client.services),
                "storage_identity_protocol": storage_protocol,
                "unsupported_storage_operations": (
                    ['migration_activation']
                    if storage_protocol == 'lynewright.ext4-storage-object.v2' else []
                ),
                "host_actions_enabled": any(p not in {'management:inspect', 'management:storage:attest'} for p in permissions)}

    @mcp.tool(name="management.services", annotations=annotations, structured_output=True)
    def services() -> dict[str, Any]:
        config, client = actor()
        audit.info("actor=%s action=services outcome=read", client.id)
        return {"items": [{"service_id": s.id} for s in config.services if s.id in client.services]}

    @mcp.tool(name="management.inspect", annotations=annotations, structured_output=True)
    async def inspect_service(service_id: str) -> dict[str, Any]:
        config, client = actor()
        service = next((s for s in config.services if s.id == service_id and s.id in client.services), None)
        if service is None:
            audit.info("actor=%s action=inspect outcome=denied", client.id)
            raise ValueError("Service unavailable")
        try:
            result = await anyio.to_thread.run_sync(inspector.inspect, service)
        except (ValueError, OSError, subprocess.SubprocessError):
            audit.info("actor=%s action=inspect service=%s outcome=unverified", client.id, service.id)
            # Never return command output, paths, environment or raw exceptions.
            return {"service_id": service.id, "ownership_verified": False, "status": "unverified"}
        audit.info("actor=%s action=inspect service=%s outcome=verified", client.id, service.id)
        return result

    if initial_config.generation is not None and initial_config.generation.profile == 'managed-private-v1':
        from deployer.management_storage_identity import StorageIdentityInspector
        storage_identity_inspector = StorageIdentityInspector(identity)

        @mcp.tool(name="management.storage_identity_preview", annotations=annotations, structured_output=True)
        async def storage_identity_preview() -> dict[str, Any]:
            """Read scoped old/proposed storage identities. Never approves adoption, rewrites pins or verifies content integrity. Unsupported filesystems refuse."""
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            try:
                return await anyio.to_thread.run_sync(storage_identity_inspector.inspect, token.token)
            except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
                raise ValueError("Storage identity preview unavailable or unverified") from None

    if staging_tools_enabled:
        @mcp.tool(name="management.release_stage", annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False), structured_output=True)
        def release_stage(service_id: str, bundle_id: str) -> dict[str, Any]:
            config, client = actor()
            if not client.release_stage or service_id not in client.services or not any(s.id == service_id for s in config.services):
                raise ValueError("Service unavailable")
            try:
                result = stage_bundle(identity.path, config, bundle_id)
            except (ValueError, OSError):
                audit.info("actor=%s action=release_stage outcome=refused", client.id)
                raise ValueError("Release bundle unavailable or unverified") from None
            audit.info("actor=%s action=release_stage service=%s outcome=staged_only", client.id, service_id)
            return result

    if schema_tool_enabled:
        @mcp.tool(name="management.sqlite_schema", annotations=annotations, structured_output=True)
        def sqlite_schema(service_id: str) -> dict[str, Any]:
            config, client = actor()
            if (not client.schema_inspect or service_id not in client.services
                    or not any(s.id == service_id for s in config.services) or config.database_path is None):
                raise ValueError("Schema unavailable")
            try:
                result = observe_schema(Path(config.database_path))
            except (OSError, ValueError, sqlite3.Error):
                audit.info("actor=%s action=sqlite_schema outcome=unavailable", client.id)
                raise ValueError("Schema unavailable") from None
            audit.info("actor=%s action=sqlite_schema service=%s outcome=observed", client.id, service_id)
            return result

    if restart_tools_enabled:
        manager = RestartManager(identity, inspector)
        mutation = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

        @mcp.tool(name="management.restart_prepare", annotations=mutation, structured_output=True)
        def restart_prepare(service_id: str) -> dict[str, Any]:
            config, client = actor()
            result = manager.prepare(config, client, service_id)
            audit.info("actor=%s action=restart_prepare service=%s outcome=pending", client.id, service_id)
            return result

        @mcp.tool(name="management.restart_get", annotations=annotations, structured_output=True)
        def restart_get(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            record = manager.journal(config).get(client.id, operation_id)
            service = manager.service(config, client, record["intent"]["services"][0])
            if record["intent"].get("service_config_sha256") != manager.config_digest(service):
                raise ValueError("Service configuration changed")
            return record | {"service_configuration": service.model_dump()}

        @mcp.tool(name="management.restart_reconcile", annotations=annotations, structured_output=True)
        def restart_reconcile(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            record = manager.journal(config).get(client.id, operation_id)
            if record["status"] != "uncertain" or record["intent"].get("action") != "restart":
                raise ValueError("Operation is not uncertain")
            service = manager.service(config, client, record["intent"]["services"][0])
            if manager.config_digest(service) != record["intent"].get("service_config_sha256"):
                raise ValueError("Service configuration changed")
            try:
                observation = inspector.inspect(service)
                state = observation.get("ActiveState", "unknown")
                substate = observation.get("SubState", "unknown")
                if state not in {"active", "inactive", "failed", "activating", "deactivating"}:
                    state = "unknown"
                if substate not in {"running", "dead", "failed", "start", "stop"}:
                    substate = "unknown"
            except (ValueError, OSError, subprocess.SubprocessError):
                state, substate = "unverified", "unknown"
            return {"operation_id": operation_id, "status": "uncertain", "claim_held": True,
                    "active_state": state, "sub_state": substate}

        @mcp.tool(name="management.restart_decide", annotations=mutation, structured_output=True)
        def restart_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
            config, client = actor()
            journal = manager.journal(config)
            record = journal.get(client.id, operation_id)
            service = manager.service(config, client, record["intent"]["services"][0])
            if record["intent"].get("action") not in {"restart", "resolve_no_effect"} or record["intent"].get("service_config_sha256") != manager.config_digest(service):
                raise ValueError("Operation unavailable")
            if choice not in {"approve", "refuse", "cancel"} or not re.fullmatch(r"[a-f0-9]{128}", signature_hex):
                raise ValueError("Invalid decision")
            decision = expected_decision(record["intent"], record["digest"], choice)
            result = journal.decide(client.id, operation_id, decision, bytes.fromhex(signature_hex))
            audit.info("actor=%s action=restart_decide service=%s outcome=%s", client.id, service.id, result["status"])
            return result

        @mcp.tool(name="management.restart_execute", annotations=mutation, structured_output=True)
        async def restart_execute(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            result = await anyio.to_thread.run_sync(manager.execute, token.token, operation_id)
            audit.info("actor=%s action=restart_execute outcome=%s", result["actor"], result["status"])
            return result

        @mcp.tool(name="management.restart_resolution_prepare", annotations=mutation, structured_output=True)
        def restart_resolution_prepare(parent_id: str) -> dict[str, Any]:
            config, client = actor()
            return manager.prepare_resolution(config, client, parent_id)

        @mcp.tool(name="management.restart_resolution_execute", annotations=mutation, structured_output=True)
        def restart_resolution_execute(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            result = manager.resolve(token.token, operation_id)
            audit.info("actor=%s action=restart_resolution outcome=%s", result["actor"], result["status"])
            return result

        candidates = CandidateManager(identity, inspector)

        @mcp.tool(name="management.candidate_prepare", annotations=mutation, structured_output=True)
        def candidate_prepare(service_id: str, candidate_id: str) -> dict[str, Any]:
            config, client = actor()
            try:
                return candidates.prepare(config, client, service_id, candidate_id)
            except Exception:
                raise ValueError("Candidate unavailable or unverified") from None

        @mcp.tool(name="management.candidate_get", annotations=annotations, structured_output=True)
        def candidate_get(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            journal = candidates.journals.journal(config)
            record = journal.get(client.id, operation_id)
            intent = record["intent"]
            if intent.get("action") != "candidate_run":
                raise ValueError("Candidate operation unavailable")
            service = candidates.service(config, client, intent["services"][0])
            if RestartManager.config_digest(service) != intent["service_config_sha256"]:
                raise ValueError("Candidate service changed")
            try:
                run = candidate_launcher.read_candidate_run(identity.path, intent["candidate_id"])
            except (ValueError, OSError, sqlite3.Error):
                run = None
            return record | {"service_configuration": service.model_dump(), "candidate_policy": candidate_launcher.POLICY,
                             "run": run}

        @mcp.tool(name="management.candidate_decide", annotations=mutation, structured_output=True)
        def candidate_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
            config, client = actor()
            journal = candidates.journals.journal(config)
            record = journal.get(client.id, operation_id)
            intent = record["intent"]
            if intent.get("action") != "candidate_run":
                raise ValueError("Candidate operation unavailable")
            service = candidates.service(config, client, intent["services"][0])
            if (RestartManager.config_digest(service) != intent["service_config_sha256"]
                    or candidates.trust_digest(config) != intent["trust_sha256"]
                    or choice not in {"approve", "refuse", "cancel"} or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)):
                raise ValueError("Candidate decision unavailable")
            decision = expected_decision(intent, record["digest"], choice)
            result = journal.decide(client.id, operation_id, decision, bytes.fromhex(signature_hex))
            audit.info("actor=%s action=candidate_decide outcome=%s", client.id, result["status"])
            return result

        @mcp.tool(name="management.candidate_apply", annotations=mutation, structured_output=True)
        async def candidate_apply(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            try:
                result = await anyio.to_thread.run_sync(candidates.apply, token.token, operation_id)
            except Exception:
                raise ValueError("Candidate execution unavailable or unverified") from None
            audit.info("actor=%s action=candidate_apply outcome=%s", result["actor"], result["status"])
            return result

        full_candidates = FullStateCandidateManager(identity, inspector)

        @mcp.tool(name="management.full_state_candidate_verify_evidence", annotations=annotations, structured_output=True)
        def full_state_candidate_verify_evidence(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            from deployer.management_transition_evidence import verify_validation_evidence
            try:
                return verify_validation_evidence(identity, inspector, token.token, operation_id)
            except Exception:
                raise ValueError("Full-state validation evidence unavailable or unverified") from None

        @mcp.tool(name="management.full_state_candidate_prepare", annotations=mutation, structured_output=True)
        def full_state_candidate_prepare(snapshot_id: str, bundle_id: str) -> dict[str, Any]:
            config, client = actor()
            try:
                result = full_candidates.prepare(config, client, snapshot_id, bundle_id)
            except Exception:
                raise ValueError("Full-state candidate unavailable or unverified") from None
            audit.info("actor=%s action=full_state_candidate_prepare outcome=pending", client.id)
            return result

        @mcp.tool(name="management.full_state_candidate_get", annotations=annotations, structured_output=True)
        def full_state_candidate_get(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            try:
                return full_candidates.get(config, client, operation_id)
            except Exception:
                raise ValueError("Full-state candidate unavailable or unverified") from None

        @mcp.tool(name="management.full_state_candidate_decide", annotations=mutation, structured_output=True)
        def full_state_candidate_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            try:
                result = full_candidates.decide(token.token, operation_id, choice, signature_hex)
            except Exception:
                raise ValueError("Full-state decision unavailable or unverified") from None
            audit.info("actor=%s action=full_state_candidate_decide outcome=%s", result["actor"], result["status"])
            return result

        @mcp.tool(name="management.full_state_candidate_apply", annotations=mutation, structured_output=True)
        async def full_state_candidate_apply(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            try:
                result = await anyio.to_thread.run_sync(full_candidates.apply, token.token, operation_id)
            except Exception:
                raise ValueError("Full-state candidate execution unavailable or unverified") from None
            audit.info("actor=%s action=full_state_candidate_apply outcome=%s", result["actor"], result["status"])
            return result

    if restart_tools_enabled:
        fences = GenerationManager(identity, GenerationHost(), RestartManager(identity, inspector).journal)
        snapshots = SnapshotManager(identity, fences, fences.host, fences.journal_factory)
        materializations = TargetStateMaterializer(identity, snapshots, fences, fences.journal_factory)
        launches = TargetGenerationLauncher(identity, materializations, fences.journal_factory)
        if target_verify_tools_enabled:
            from deployer.management_target_verify import TargetVerificationManager
            target_checks = TargetVerificationManager(identity, launches, fences.journal_factory)

            def checked_target(call, *args):
                try:
                    return call(*args)
                except Exception:
                    raise ValueError("Target verification unavailable or unverified") from None

            def target_token():
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return token.token

            target_annotations = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

            @mcp.tool(name="management.generation_target_verify_prepare", annotations=target_annotations, structured_output=True)
            async def target_verify_prepare(launch_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_target, target_checks.prepare, target_token(), launch_id)

            @mcp.tool(name="management.generation_target_verify_decide", annotations=target_annotations, structured_output=True)
            async def target_verify_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_target, target_checks.decide,
                                                     target_token(), operation_id, choice, signature_hex)

            @mcp.tool(name="management.generation_target_verify_apply", annotations=target_annotations, structured_output=True)
            async def target_verify_apply(operation_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_target, target_checks.apply, target_token(), operation_id)

            @mcp.tool(name="management.generation_target_verify_get", annotations=annotations, structured_output=True)
            async def target_verify_get(operation_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_target, target_checks.get, target_token(), operation_id)

            @mcp.tool(name="management.generation_target_verify_reconcile", annotations=target_annotations, structured_output=True)
            async def target_verify_reconcile(operation_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_target, target_checks.reconcile, target_token(), operation_id)

        if cutover_tools_enabled:
            from deployer.management_generation_cutover import CutoverHost, CutoverManager, RollbackManager
            cutover_host = CutoverHost(launches, fences.host)
            cutovers = CutoverManager(identity, fences.journal_factory, cutover_host, launches)
            rollbacks = RollbackManager(identity, fences.journal_factory, cutover_host)

            def checked_cutover(call, *args):
                try:
                    return call(*args)
                except Exception:
                    raise ValueError("Generation cutover unavailable, refused or unverified") from None

            @mcp.tool(name="management.generation_cutover_prepare", annotations=target_annotations, structured_output=True)
            async def cutover_prepare(verification_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_cutover, cutovers.prepare, target_token(), verification_id)

            @mcp.tool(name="management.generation_cutover_decide", annotations=target_annotations, structured_output=True)
            async def cutover_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_cutover, cutovers.decide, target_token(), operation_id, choice, signature_hex)

            @mcp.tool(name="management.generation_cutover_apply", annotations=target_annotations, structured_output=True)
            async def cutover_apply(operation_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_cutover, cutovers.apply, target_token(), operation_id)

            @mcp.tool(name="management.generation_cutover_admit", annotations=target_annotations, structured_output=True)
            async def cutover_admit(operation_id: str, admission_signature_hex: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_cutover, cutovers.admit, target_token(), operation_id, admission_signature_hex)

            @mcp.tool(name="management.generation_cutover_get", annotations=annotations, structured_output=True)
            async def cutover_get(operation_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_cutover, cutovers.get, target_token(), operation_id)

            @mcp.tool(name="management.generation_cutover_reconcile", annotations=target_annotations, structured_output=True)
            async def cutover_reconcile(operation_id: str) -> dict[str, Any]:
                return await anyio.to_thread.run_sync(checked_cutover, cutovers.reconcile, target_token(), operation_id)

            if any(c.generation_rollback for c in initial_config.clients):
                @mcp.tool(name="management.generation_rollback_prepare", annotations=target_annotations, structured_output=True)
                async def rollback_prepare(cutover_id: str) -> dict[str, Any]:
                    return await anyio.to_thread.run_sync(checked_cutover, rollbacks.prepare, target_token(), cutover_id)

                @mcp.tool(name="management.generation_rollback_decide", annotations=target_annotations, structured_output=True)
                async def rollback_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                    return await anyio.to_thread.run_sync(checked_cutover, rollbacks.decide, target_token(), operation_id, choice, signature_hex)

                @mcp.tool(name="management.generation_rollback_apply", annotations=target_annotations, structured_output=True)
                async def rollback_apply(operation_id: str) -> dict[str, Any]:
                    return await anyio.to_thread.run_sync(checked_cutover, rollbacks.apply, target_token(), operation_id)

                @mcp.tool(name="management.generation_rollback_get", annotations=annotations, structured_output=True)
                async def rollback_get(operation_id: str) -> dict[str, Any]:
                    return await anyio.to_thread.run_sync(checked_cutover, rollbacks.get, target_token(), operation_id)

                @mcp.tool(name="management.generation_rollback_reconcile", annotations=target_annotations, structured_output=True)
                async def rollback_reconcile(operation_id: str) -> dict[str, Any]:
                    return await anyio.to_thread.run_sync(checked_cutover, rollbacks.reconcile, target_token(), operation_id)

        recoveries = GenerationRecoveryManager(identity, fences.host, launches, fences.journal_factory)
        if storage_attestation_tools_enabled:
            from deployer.management_storage_adoption import StorageAdoptionManager
            storage_attestations = StorageAdoptionManager(identity, fences.journal_factory)
        if readiness_refresh_tools_enabled:
            from deployer.management_readiness_refresh import ReadinessRefreshManager
            readiness_refresh = ReadinessRefreshManager(identity, fences.journal_factory)
            from deployer.management_readiness_finalize import ReadinessFinalizer
            readiness_finalizer = ReadinessFinalizer(readiness_refresh)
        if ingress_restart_tools_enabled:
            from deployer.management_ingress_restart import IngressRestartManager
            ingress_restart = IngressRestartManager(identity, fences.host, fences.journal_factory, inspector, readiness_refresh)
        fence_annotations = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

        def fence_result(call, *args):
            try:
                return call(*args)
            except Exception:
                raise ValueError("Generation fence unavailable or unverified") from None

        @mcp.tool(name="management.generation_fence_prepare", annotations=fence_annotations, structured_output=True)
        async def generation_fence_prepare() -> dict[str, Any]:
            config, client = actor()
            result = await anyio.to_thread.run_sync(fence_result, fences.prepare, config, client)
            audit.info("actor=%s action=generation_fence_prepare outcome=pending", client.id)
            return result

        @mcp.tool(name="management.generation_fence_get", annotations=annotations, structured_output=True)
        def generation_fence_get(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            return fence_result(fences.get, config, client, operation_id)

        @mcp.tool(name="management.generation_fence_decide", annotations=fence_annotations, structured_output=True)
        def generation_fence_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
            config, client = actor()
            record = fence_result(fences.get, config, client, operation_id)
            if choice not in {"approve", "refuse", "cancel"} or not re.fullmatch(r"[a-f0-9]{128}", signature_hex):
                raise ValueError("Invalid generation decision")
            decision = expected_decision(record["intent"], record["digest"], choice)
            result = fence_result(RestartManager(identity, inspector).journal(config).decide,
                                  client.id, operation_id, decision, bytes.fromhex(signature_hex))
            audit.info("actor=%s action=generation_fence_decide outcome=%s", client.id, result["status"])
            return result

        @mcp.tool(name="management.generation_fence_apply", annotations=fence_annotations, structured_output=True)
        async def generation_fence_apply(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            result = await anyio.to_thread.run_sync(fence_result, fences.apply, token.token, operation_id)
            audit.info("actor=%s action=generation_fence_apply outcome=%s", result["actor"], result["status"])
            return result

        @mcp.tool(name="management.generation_fence_reconcile", annotations=fence_annotations, structured_output=True)
        async def generation_fence_reconcile(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            result = await anyio.to_thread.run_sync(fence_result, fences.reconcile, config, client, operation_id)
            audit.info("actor=%s action=generation_fence_reconcile outcome=%s", client.id, result["status"])
            return result

        @mcp.tool(name="management.generation_snapshot_prepare", annotations=fence_annotations, structured_output=True)
        async def generation_snapshot_prepare(fence_id: str) -> dict[str, Any]:
            config, client = actor()
            result = await anyio.to_thread.run_sync(fence_result, snapshots.prepare, config, client, fence_id)
            audit.info("actor=%s action=generation_snapshot_prepare outcome=pending", client.id)
            return result

        @mcp.tool(name="management.generation_snapshot_get", annotations=annotations, structured_output=True)
        def generation_snapshot_get(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            return fence_result(snapshots.get, config, client, operation_id)

        @mcp.tool(name="management.generation_snapshot_decide", annotations=fence_annotations, structured_output=True)
        def generation_snapshot_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
            config, client = actor()
            record = fence_result(snapshots.get, config, client, operation_id)
            if choice not in {"approve", "refuse", "cancel"} or not re.fullmatch(r"[a-f0-9]{128}", signature_hex):
                raise ValueError("Invalid snapshot decision")
            decision = expected_decision(record["intent"], record["digest"], choice)
            result = fence_result(RestartManager(identity, inspector).journal(config).decide,
                                  client.id, operation_id, decision, bytes.fromhex(signature_hex))
            audit.info("actor=%s action=generation_snapshot_decide outcome=%s", client.id, result["status"])
            return result

        @mcp.tool(name="management.generation_snapshot_apply", annotations=fence_annotations, structured_output=True)
        async def generation_snapshot_apply(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            result = await anyio.to_thread.run_sync(fence_result, snapshots.apply, token.token, operation_id)
            audit.info("actor=%s action=generation_snapshot_apply outcome=%s", result["actor"], result["status"])
            return result

        @mcp.tool(name="management.generation_snapshot_verify", annotations=annotations, structured_output=True)
        async def generation_snapshot_verify(operation_id: str) -> dict[str, Any]:
            config, client = actor()
            result = await anyio.to_thread.run_sync(fence_result, snapshots.verify, config, client, operation_id)
            audit.info("actor=%s action=generation_snapshot_verify outcome=verified", client.id)
            return result

        if target_materialization_tools_enabled:
            @mcp.tool(name="management.generation_materialize_prepare", annotations=fence_annotations, structured_output=True)
            async def generation_materialize_prepare(fence_id: str, snapshot_id: str, target_generation: str,
                                                     target_bundle_id: str | None = None) -> dict[str, Any]:
                """For a staged legacy source, pass the exact signed v2 target bundle ID."""
                config, client = actor()
                result = await anyio.to_thread.run_sync(fence_result, materializations.prepare,
                    config, client, fence_id, snapshot_id, target_generation, target_bundle_id)
                audit.info("actor=%s action=generation_materialize_prepare outcome=pending", client.id)
                return result

            @mcp.tool(name="management.generation_materialize_get", annotations=annotations, structured_output=True)
            def generation_materialize_get(operation_id: str) -> dict[str, Any]:
                config, client = actor()
                return fence_result(materializations.get, config, client, operation_id)

            @mcp.tool(name="management.generation_materialize_decide", annotations=fence_annotations, structured_output=True)
            def generation_materialize_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                config, client = actor()
                record = fence_result(materializations.get, config, client, operation_id)
                if (record["status"] != "pending" or choice not in {"approve", "refuse", "cancel"}
                        or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)):
                    raise ValueError("Invalid target-state decision")
                decision = expected_decision(record["intent"], record["digest"], choice)
                result = fence_result(RestartManager(identity, inspector).journal(config).decide,
                    client.id, operation_id, decision, bytes.fromhex(signature_hex))
                audit.info("actor=%s action=generation_materialize_decide outcome=%s", client.id, result["status"])
                return result

            @mcp.tool(name="management.generation_materialize_apply", annotations=fence_annotations, structured_output=True)
            async def generation_materialize_apply(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(fence_result, materializations.apply, token.token, operation_id)
                audit.info("actor=%s action=generation_materialize_apply outcome=%s", result["actor"], result["status"])
                return result

            @mcp.tool(name="management.generation_materialize_verify", annotations=annotations, structured_output=True)
            def generation_materialize_verify(operation_id: str) -> dict[str, Any]:
                config, client = actor()
                return fence_result(materializations.verify, config, client, operation_id)

            @mcp.tool(name="management.generation_materialize_reconcile", annotations=fence_annotations, structured_output=True)
            def generation_materialize_reconcile(operation_id: str) -> dict[str, Any]:
                config, client = actor()
                result = fence_result(materializations.reconcile, config, client, operation_id)
                audit.info("actor=%s action=generation_materialize_reconcile outcome=%s", client.id, result["status"])
                return result

        if target_launch_tools_enabled:
            @mcp.tool(name="management.generation_launch_prepare", annotations=fence_annotations, structured_output=True)
            async def generation_launch_prepare(materialization_id: str) -> dict[str, Any]:
                config, client = actor()
                result = await anyio.to_thread.run_sync(fence_result, launches.prepare, config, client, materialization_id)
                audit.info("actor=%s action=generation_launch_prepare outcome=pending", client.id)
                return result

            @mcp.tool(name="management.generation_launch_get", annotations=annotations, structured_output=True)
            def generation_launch_get(operation_id: str) -> dict[str, Any]:
                config, client = actor()
                return fence_result(launches.get, config, client, operation_id)

            @mcp.tool(name="management.generation_launch_decide", annotations=fence_annotations, structured_output=True)
            def generation_launch_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                config, client = actor()
                record = fence_result(launches.get, config, client, operation_id)
                if (record["status"] != "pending" or choice not in {"approve", "refuse", "cancel"}
                        or not re.fullmatch(r"[a-f0-9]{128}", signature_hex)):
                    raise ValueError("Invalid target launch decision")
                decision = expected_decision(record["intent"], record["digest"], choice)
                result = fence_result(RestartManager(identity, inspector).journal(config).decide,
                    client.id, operation_id, decision, bytes.fromhex(signature_hex))
                audit.info("actor=%s action=generation_launch_decide outcome=%s", client.id, result["status"])
                return result

            @mcp.tool(name="management.generation_launch_apply", annotations=fence_annotations, structured_output=True)
            async def generation_launch_apply(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(fence_result, launches.apply, token.token, operation_id)
                audit.info("actor=%s action=generation_launch_apply outcome=%s", result["actor"], result["status"])
                return result

            @mcp.tool(name="management.generation_launch_reconcile", annotations=fence_annotations, structured_output=True)
            def generation_launch_reconcile(operation_id: str) -> dict[str, Any]:
                config, client = actor()
                result = fence_result(launches.reconcile, config, client, operation_id)
                audit.info("actor=%s action=generation_launch_reconcile outcome=%s", client.id, result["status"])
                return result

            @mcp.tool(name="management.generation_launch_verify", annotations=annotations, structured_output=True)
            async def generation_launch_verify(operation_id: str) -> dict[str, Any]:
                config, client = actor()
                result = await anyio.to_thread.run_sync(fence_result, launches.verify, config, client, operation_id)
                audit.info("actor=%s action=generation_launch_verify outcome=verified", client.id)
                return result

        if generation_recovery_tools_enabled:
            def register_recovery_tools(action: str, suffix: str) -> None:
                def safe(call, *args):
                    try:
                        return call(*args)
                    except Exception:
                        raise ValueError("Generation recovery unavailable or unverified") from None

                if action == "generation_target_retire":
                    @mcp.tool(name=f"management.generation_target_retire_prepare", annotations=fence_annotations, structured_output=True)
                    async def prepare(launch_id: str) -> dict[str, Any]:
                        config, client = actor()
                        result = await anyio.to_thread.run_sync(safe, recoveries.prepare_retire, config, client, launch_id)
                        audit.info("actor=%s action=%s_prepare outcome=pending", client.id, action)
                        return result
                else:
                    @mcp.tool(name=f"management.generation_source_resume_prepare", annotations=fence_annotations, structured_output=True)
                    async def prepare(launch_id: str, retire_id: str) -> dict[str, Any]:
                        config, client = actor()
                        result = await anyio.to_thread.run_sync(safe, recoveries.prepare_resume, config, client, launch_id, retire_id)
                        audit.info("actor=%s action=%s_prepare outcome=pending", client.id, action)
                        return result

                @mcp.tool(name=f"management.{suffix}_get", annotations=annotations, structured_output=True)
                def get_recovery(operation_id: str) -> dict[str, Any]:
                    config, client = actor()
                    return safe(recoveries.get, config, client, operation_id, action)

                @mcp.tool(name=f"management.{suffix}_decide", annotations=fence_annotations, structured_output=True)
                def decide_recovery(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                    token = get_access_token()
                    if token is None:
                        raise ValueError("Management authentication required")
                    result = safe(recoveries.decide, token.token, action, operation_id, choice, signature_hex)
                    audit.info("actor=%s action=%s_decide outcome=%s", result["actor"], suffix, result["status"])
                    return result

                @mcp.tool(name=f"management.{suffix}_apply", annotations=fence_annotations, structured_output=True)
                async def apply_recovery(operation_id: str) -> dict[str, Any]:
                    token = get_access_token()
                    if token is None:
                        raise ValueError("Management authentication required")
                    result = await anyio.to_thread.run_sync(safe, recoveries.apply, token.token, operation_id, action)
                    audit.info("actor=%s action=%s_apply outcome=%s", result["actor"], suffix, result["status"])
                    return result

                @mcp.tool(name=f"management.{suffix}_reconcile", annotations=fence_annotations, structured_output=True)
                def reconcile_recovery(operation_id: str) -> dict[str, Any]:
                    token = get_access_token()
                    if token is None:
                        raise ValueError("Management authentication required")
                    result = safe(recoveries.reconcile, token.token, operation_id, action)
                    _, client = identity.authenticate(token.token)
                    audit.info("actor=%s action=%s_reconcile outcome=%s", client.id, suffix, result["status"])
                    return result

                @mcp.tool(name=f"management.{suffix}_verify", annotations=annotations, structured_output=True)
                def verify_recovery(operation_id: str) -> dict[str, Any]:
                    config, client = actor()
                    return safe(recoveries.verify, config, client, operation_id, action)

            register_recovery_tools("generation_target_retire", "generation_target_retire")
            register_recovery_tools("generation_source_resume", "generation_source_resume")

        if storage_attestation_tools_enabled:
            storage_annotations = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=False)

            def safe_storage(call, *args):
                try:
                    return call(*args)
                except Exception:
                    raise ValueError('Storage attestation unavailable or unverified') from None

            @mcp.tool(name='management.storage_attestation_prepare', annotations=storage_annotations, structured_output=True)
            async def storage_attestation_prepare() -> dict[str, Any]:
                """Prepare an inactive, append-only storage attestation for independent signing. Cannot migrate records, activate v2 or alter services/credentials."""
                token = get_access_token()
                if token is None:
                    raise ValueError('Management authentication required')
                return await anyio.to_thread.run_sync(safe_storage, storage_attestations.prepare, token.token)

            @mcp.tool(name='management.storage_migration_preflight', annotations=annotations, structured_output=True)
            async def storage_migration_preflight(attestation_id: str, fence_id: str | None = None) -> dict[str, Any]:
                """Read the exact inactive attestation and current source fence prerequisites. Grants no migration authority."""
                from deployer.management_storage_migration import preflight
                token = get_access_token()
                if token is None:
                    raise ValueError('Management authentication required')
                return await anyio.to_thread.run_sync(safe_storage, preflight, storage_attestations, token.token,
                                                      attestation_id, fence_id)

            if any(c.storage_identity_adopt and c.generation_fence for c in initial_config.clients):
                from deployer.management_storage_migration import MigrationFenceManager
                migration_fences = MigrationFenceManager(storage_attestations)

                async def migration_fence_call(call, *args):
                    token = get_access_token()
                    if token is None:
                        raise ValueError('Management authentication required')
                    try:
                        return await anyio.to_thread.run_sync(call, token.token, *args)
                    except Exception:
                        raise ValueError('Stopped-source migration fence unavailable or unverified') from None

                @mcp.tool(name='management.storage_migration_fence_prepare', annotations=storage_annotations, structured_output=True)
                async def storage_migration_fence_prepare(attestation_id: str) -> dict[str, Any]:
                    """Prepare a separately signed claim on the already-stopped remapped source services."""
                    return await migration_fence_call(migration_fences.prepare, attestation_id)

                @mcp.tool(name='management.storage_migration_fence_decide', annotations=storage_annotations, structured_output=True)
                async def storage_migration_fence_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                    return await migration_fence_call(migration_fences.decide, operation_id, choice, signature_hex)

                @mcp.tool(name='management.storage_migration_fence_apply', annotations=storage_annotations, structured_output=True)
                async def storage_migration_fence_apply(operation_id: str) -> dict[str, Any]:
                    """Claim the services after fresh stopped-state verification. No container actions."""
                    return await migration_fence_call(migration_fences.apply, operation_id)

                @mcp.tool(name='management.storage_migration_fence_get', annotations=annotations, structured_output=True)
                async def storage_migration_fence_get(operation_id: str) -> dict[str, Any]:
                    """Read the retained signed claim without replaying any action."""
                    return await migration_fence_call(migration_fences.get, operation_id)

                from deployer.management_storage_fence_release import MigrationFenceReleaseManager
                fence_releases = MigrationFenceReleaseManager(storage_attestations)

                @mcp.tool(name='management.storage_migration_fence_release_prepare', annotations=storage_annotations, structured_output=True)
                async def storage_migration_fence_release_prepare(fence_id: str) -> dict[str, Any]:
                    """Prepare an independently signed release of the stopped source's exact service claim."""
                    return await migration_fence_call(fence_releases.prepare, fence_id)

                @mcp.tool(name='management.storage_migration_fence_release_decide', annotations=storage_annotations, structured_output=True)
                async def storage_migration_fence_release_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                    return await migration_fence_call(fence_releases.decide, operation_id, choice, signature_hex)

                @mcp.tool(name='management.storage_migration_fence_release_apply', annotations=storage_annotations, structured_output=True)
                async def storage_migration_fence_release_apply(operation_id: str) -> dict[str, Any]:
                    """Release only the approved claim after verifying the source remains stopped."""
                    return await migration_fence_call(fence_releases.apply, operation_id)

                @mcp.tool(name='management.storage_migration_fence_release_get', annotations=annotations, structured_output=True)
                async def storage_migration_fence_release_get(operation_id: str) -> dict[str, Any]:
                    """Read the retained release without replaying it."""
                    return await migration_fence_call(fence_releases.get, operation_id)

                if initial_config.snapshot_stores and any(
                        c.storage_identity_adopt and c.generation_fence and c.generation_snapshot
                        for c in initial_config.clients):
                    from deployer.management_storage_stage import MigrationStageManager
                    migration_stages = MigrationStageManager(storage_attestations)

                    @mcp.tool(name='management.storage_migration_stage_prepare', annotations=storage_annotations, structured_output=True)
                    async def storage_migration_stage_prepare(fence_id: str) -> dict[str, Any]:
                        """Prepare an independently approved private v2 copy of the already-stopped source."""
                        return await migration_fence_call(migration_stages.prepare, fence_id)

                    @mcp.tool(name='management.storage_migration_stage_decide', annotations=storage_annotations, structured_output=True)
                    async def storage_migration_stage_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                        return await migration_fence_call(migration_stages.decide, operation_id, choice, signature_hex)

                    @mcp.tool(name='management.storage_migration_stage_apply', annotations=storage_annotations, structured_output=True)
                    async def storage_migration_stage_apply(operation_id: str) -> dict[str, Any]:
                        return await migration_fence_call(migration_stages.apply, operation_id)

                    @mcp.tool(name='management.storage_migration_stage_get', annotations=annotations, structured_output=True)
                    async def storage_migration_stage_get(operation_id: str) -> dict[str, Any]:
                        return await migration_fence_call(migration_stages.get, operation_id)

                    @mcp.tool(name='management.storage_migration_stage_reconcile', annotations=storage_annotations, structured_output=True)
                    async def storage_migration_stage_reconcile(operation_id: str) -> dict[str, Any]:
                        """Reconcile a retained receipt or an interrupted copy without replay."""
                        return await migration_fence_call(migration_stages.reconcile, operation_id)

            @mcp.tool(name='management.storage_attestation_get', annotations=annotations, structured_output=True)
            async def storage_attestation_get(operation_id: str) -> dict[str, Any]:
                """Read an owned storage attestation; adopted_not_active is never runtime activation."""
                token = get_access_token()
                if token is None:
                    raise ValueError('Management authentication required')
                return await anyio.to_thread.run_sync(safe_storage, storage_attestations.get, token.token, operation_id)

            @mcp.tool(name='management.storage_attestation_decide', annotations=storage_annotations, structured_output=True)
            async def storage_attestation_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                """Record the independent signature for an exact inactive attestation."""
                token = get_access_token()
                if token is None:
                    raise ValueError('Management authentication required')
                return await anyio.to_thread.run_sync(safe_storage, storage_attestations.decide, token.token, operation_id, choice, signature_hex)

            @mcp.tool(name='management.storage_attestation_apply', annotations=storage_annotations, structured_output=True)
            async def storage_attestation_apply(operation_id: str) -> dict[str, Any]:
                """Atomically append a reviewed inactive attestation. No original record, service or credential changes."""
                token = get_access_token()
                if token is None:
                    raise ValueError('Management authentication required')
                return await anyio.to_thread.run_sync(safe_storage, storage_attestations.apply, token.token, operation_id)

            @mcp.tool(name='management.storage_attestation_reconcile', annotations=annotations, structured_output=True)
            async def storage_attestation_reconcile(operation_id: str) -> dict[str, Any]:
                """Read and verify the retained attestation without repeating any write."""
                token = get_access_token()
                if token is None:
                    raise ValueError('Management authentication required')
                return await anyio.to_thread.run_sync(safe_storage, storage_attestations.reconcile, token.token, operation_id)

        if readiness_refresh_tools_enabled:
            def safe_readiness(call, *args):
                try:
                    return call(*args)
                except Exception:
                    raise ValueError("Readiness refresh unavailable or unverified") from None

            @mcp.tool(name="management.readiness_refresh_prepare", annotations=fence_annotations, structured_output=True)
            async def readiness_refresh_prepare(source_resume_id: str | None = None) -> dict[str, Any]:
                """Omit the ID to renew readiness for an unchanged healthy generation; supply a verified source-resume ID after recovery. Requires the refresh grant and a separate human readiness signature. Never starts services or opens ingress."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(safe_readiness, readiness_refresh.prepare, token.token, source_resume_id)
                audit.info("actor=%s action=readiness_refresh_prepare outcome=pending", result["intent"]["management_actor"])
                return result

            @mcp.tool(name="management.readiness_refresh_get", annotations=annotations, structured_output=True)
            async def readiness_refresh_get(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_refresh.get, token.token, operation_id)

            @mcp.tool(name="management.readiness_refresh_decide", annotations=fence_annotations, structured_output=True)
            async def readiness_refresh_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(safe_readiness, readiness_refresh.decide, token.token, operation_id, choice, signature_hex)
                audit.info("actor=%s action=readiness_refresh_decide outcome=%s", identity.authenticate(token.token)[1].id, result["status"])
                return result

            @mcp.tool(name="management.readiness_refresh_apply", annotations=fence_annotations, structured_output=True)
            async def readiness_refresh_apply(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(safe_readiness, readiness_refresh.apply, token.token, operation_id)
                audit.info("actor=%s action=readiness_refresh_apply outcome=%s", identity.authenticate(token.token)[1].id, result["status"])
                return result

            @mcp.tool(name="management.readiness_refresh_reconcile", annotations=fence_annotations, structured_output=True)
            async def readiness_refresh_reconcile(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(safe_readiness, readiness_refresh.reconcile, token.token, operation_id)
                audit.info("actor=%s action=readiness_refresh_reconcile outcome=%s", identity.authenticate(token.token)[1].id, result["status"])
                return result

            @mcp.tool(name="management.readiness_refresh_verify", annotations=annotations, structured_output=True)
            async def readiness_refresh_verify(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_refresh.verify, token.token, operation_id)

        if readiness_refresh_tools_enabled:
            @mcp.tool(name="management.readiness_retirement_prepare", annotations=fence_annotations, structured_output=True)
            async def readiness_retirement_prepare(parent_operation_id: str) -> dict[str, Any]:
                """Request fresh human approval to revoke an exact expired unpublished candidate and resolve its fence. No issuance, file publication or traffic activation."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_finalizer.prepare_retirement, token.token, parent_operation_id)

            @mcp.tool(name="management.readiness_finalization_prepare", annotations=fence_annotations, structured_output=True)
            async def readiness_finalization_prepare(parent_operation_id: str) -> dict[str, Any]:
                """Request a fresh human signature to publish an exact retained uncertain renewal candidate. Never issues a token, extends expiry, or opens traffic."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_finalizer.prepare, token.token, parent_operation_id)

            @mcp.tool(name="management.readiness_finalization_get", annotations=annotations, structured_output=True)
            async def readiness_finalization_get(operation_id: str) -> dict[str, Any]:
                """Read retained credential-completion status without credential bytes."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_finalizer.get, token.token, operation_id)

            @mcp.tool(name="management.readiness_finalization_decide", annotations=fence_annotations, structured_output=True)
            async def readiness_finalization_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                """Record the independent human signature for this exact retained candidate."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_finalizer.decide, token.token, operation_id, choice, signature_hex)

            @mcp.tool(name="management.readiness_finalization_apply", annotations=fence_annotations, structured_output=True)
            async def readiness_finalization_apply(operation_id: str) -> dict[str, Any]:
                """Publish once after fresh exact approval; never issue or extend a credential."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_finalizer.apply, token.token, operation_id)

            @mcp.tool(name="management.readiness_finalization_reconcile", annotations=fence_annotations, structured_output=True)
            async def readiness_finalization_reconcile(operation_id: str) -> dict[str, Any]:
                """Observe interrupted completion without issuing, revoking or publishing again."""
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_readiness, readiness_finalizer.reconcile, token.token, operation_id)

        if ingress_restart_tools_enabled:
            def safe_ingress_restart(call, *args):
                try:
                    return call(*args)
                except Exception:
                    raise ValueError("Closed-ingress restart unavailable or unverified") from None

            @mcp.tool(name="management.ingress_restart_prepare", annotations=fence_annotations, structured_output=True)
            async def ingress_restart_prepare(source_resume_id: str, refresh_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                result = await anyio.to_thread.run_sync(safe_ingress_restart, ingress_restart.prepare,
                    token.token, source_resume_id, refresh_id)
                audit.info("actor=%s action=ingress_restart_prepare outcome=pending", result["intent"]["actor"])
                return result

            @mcp.tool(name="management.ingress_restart_get", annotations=annotations, structured_output=True)
            def ingress_restart_get(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return safe_ingress_restart(ingress_restart.get, token.token, operation_id)

            @mcp.tool(name="management.ingress_restart_decide", annotations=fence_annotations, structured_output=True)
            def ingress_restart_decide(operation_id: str, choice: str, signature_hex: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return safe_ingress_restart(ingress_restart.decide, token.token, operation_id, choice, signature_hex)

            @mcp.tool(name="management.ingress_restart_apply", annotations=fence_annotations, structured_output=True)
            async def ingress_restart_apply(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return await anyio.to_thread.run_sync(safe_ingress_restart, ingress_restart.apply, token.token, operation_id)

            @mcp.tool(name="management.ingress_restart_verify", annotations=annotations, structured_output=True)
            def ingress_restart_verify(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return safe_ingress_restart(ingress_restart.verify, token.token, operation_id)

            @mcp.tool(name="management.ingress_restart_reconcile", annotations=fence_annotations, structured_output=True)
            def ingress_restart_reconcile(operation_id: str) -> dict[str, Any]:
                token = get_access_token()
                if token is None:
                    raise ValueError("Management authentication required")
                return safe_ingress_restart(ingress_restart.reconcile, token.token, operation_id)

    if ingress_tools_enabled:
        ingress_mutation = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

        def ingress_authorize(token: str, installation: str, generation_id: str) -> dict[str, str]:
            config, client = identity.authenticate(token)
            generation_config = config.generation
            member = next((m for m in generation_config.members if m.role == "ingress"), None) if generation_config else None
            if (config.installation_id != installation or not client.ingress_activate
                    or generation_config is None or generation_config.id != generation_id
                    or member is None or member.service_id not in client.services):
                raise ValueError("Ingress activation unavailable")
            members = {m.role: m for m in generation_config.members}
            if set(members) != {"ingress", "api", "mcp"}:
                raise ValueError("Ingress activation unavailable")
            service = next((s for s in config.services if s.id == member.service_id), None)
            if service is None:
                raise ValueError("Ingress activation unavailable")
            observation = inspector.inspect(service)
            if not isinstance(observation, dict) or observation.get("ownership_verified") is not True:
                raise ValueError("Ingress activation unavailable")

            registration, _, ingress, binding, resources, expected_env = ingress_activation.launcher._facts(
                installation, generation_id)
            host = ingress_activation.launcher.generation
            ingress_container = ingress_activation.launcher.observe(installation, generation_id)
            if (registration["installation_id"] != config.installation_id
                    or ingress["installation_id"] != config.installation_id
                    or registration["runtime_uid"] != os.getuid()
                    or ingress["runtime_uid"] != registration["runtime_uid"]
                    or members["api"].container_id != resources["api"]
                    or members["mcp"].container_id != resources["mcp"]
                    or members["ingress"].container_id != ingress_container["container_id"]
                    or any(members[role].image_id.removeprefix("sha256:") != registration["image_id"].removeprefix("sha256:")
                           for role in ("api", "mcp"))
                    or members["ingress"].image_id.removeprefix("sha256:") != ingress["image_id"].removeprefix("sha256:")
                    or set(generation_config.volumes) != {resources["data"], resources["packages"]}
                    or set(generation_config.networks) != {resources["network"]}):
                raise ValueError("Ingress activation unavailable")
            observed_members = host._observe(registration, resources,
                                             host._labels(installation, generation_id, binding["nonce"]), expected_env)
            for role in ("api", "mcp"):
                if members[role].runtime_sha256 != observed_members[role]["runtime_sha256"]:
                    raise ValueError("Ingress activation unavailable")
            ingress_id = members["ingress"].container_id
            ingress_values = host._json(["container", "inspect", "--format=json", ingress_id])
            if (len(ingress_values) != 1 or ingress_values[0].get("Id") != ingress_id
                    or ingress_values[0]["Image"].removeprefix("sha256:") != ingress["image_id"].removeprefix("sha256:")
                    or members["ingress"].runtime_sha256 != host.runtime_digest(ingress_values[0])):
                raise ValueError("Ingress activation unavailable")
            current_config, current_client = identity.authenticate(token)
            if current_config != config or current_client.id != client.id or not current_client.ingress_activate:
                raise ValueError("Ingress activation unavailable")
            registration, _, grant, _ = ingress_activation._authorization(config.installation_id, generation_id)
            if (grant["actor"] != client.id or not hasattr(os, "getuid")
                    or os.getuid() != registration["runtime_uid"]):
                raise ValueError("Ingress activation unavailable")
            scope = {"installation_id": config.installation_id, "audience": config.audience,
                     "generation": generation_config.model_dump(), "service": service.model_dump()}
            return {"actor": client.id, "service_configuration_sha256": hashlib.sha256(canonical(scope)).hexdigest()}

        def ingress_call(token: str, action: str, operation_id: str | None = None,
                         signature_hex: str | None = None) -> dict[str, Any]:
            config, client = identity.authenticate(token)
            generation_config = config.generation
            member = next((m for m in generation_config.members if m.role == "ingress" and m.service_id in client.services), None) if generation_config else None
            if not client.ingress_activate or generation_config is None or member is None:
                raise ValueError("Ingress activation unavailable")
            generation_id = generation_config.id
            authorize = lambda installation, generation: ingress_authorize(token, installation, generation)
            operations = {
                "prepare": lambda: ingress_activation.prepare(config.installation_id, generation_id, authorize=authorize),
                "decide": lambda: ingress_activation.decide(config.installation_id, generation_id, operation_id, signature_hex, authorize=authorize),
                "apply": lambda: ingress_activation.apply(config.installation_id, generation_id, operation_id, authorize=authorize),
                "get": lambda: ingress_activation.get(config.installation_id, generation_id, operation_id, authorize=authorize),
                "reconcile": lambda: ingress_activation.reconcile(config.installation_id, generation_id, operation_id, authorize=authorize),
            }
            try:
                if action == "apply":
                    from deployer.management_readiness_refresh import ReadinessRefreshManager
                    _, generation_root, *_ = ingress_activation.launcher._facts(config.installation_id, generation_id)
                    with ReadinessRefreshManager.generation_lock(generation_root, config.installation_id, generation_id):
                        result = operations[action]()
                else:
                    result = operations[action]()
            except Exception:
                audit.info("actor=%s action=ingress_%s outcome=unavailable", client.id, action)
                raise ValueError("Ingress activation unavailable or unverified") from None
            audit.info("actor=%s action=ingress_%s outcome=%s", client.id, action, result.get("status", "observed"))
            return result

        @mcp.tool(name="management.ingress_activation_prepare", annotations=ingress_mutation, structured_output=True)
        async def ingress_activation_prepare() -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            return await anyio.to_thread.run_sync(ingress_call, token.token, "prepare")

        @mcp.tool(name="management.ingress_activation_decide", annotations=ingress_mutation, structured_output=True)
        async def ingress_activation_decide(operation_id: str, signature_hex: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            if not re.fullmatch(r"[a-f0-9]{32}", operation_id) or not re.fullmatch(r"[a-f0-9]{128}", signature_hex):
                raise ValueError("Invalid activation decision")
            return await anyio.to_thread.run_sync(ingress_call, token.token, "decide", operation_id, signature_hex)

        @mcp.tool(name="management.ingress_activation_apply", annotations=ingress_mutation, structured_output=True)
        async def ingress_activation_apply(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
                raise ValueError("Invalid activation operation")
            return await anyio.to_thread.run_sync(ingress_call, token.token, "apply", operation_id)

        @mcp.tool(name="management.ingress_activation_get", annotations=annotations, structured_output=True)
        async def ingress_activation_get(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
                raise ValueError("Invalid activation operation")
            return await anyio.to_thread.run_sync(ingress_call, token.token, "get", operation_id)

        @mcp.tool(name="management.ingress_activation_reconcile", annotations=annotations, structured_output=True)
        async def ingress_activation_reconcile(operation_id: str) -> dict[str, Any]:
            token = get_access_token()
            if token is None:
                raise ValueError("Management authentication required")
            if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
                raise ValueError("Invalid activation operation")
            return await anyio.to_thread.run_sync(ingress_call, token.token, "reconcile", operation_id)

    return mcp


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    if sys.platform != "linux" or os.getuid() == 0:
        raise SystemExit("Management inspection requires a non-root Linux account")
    os.umask(0o077)
    identity = ManagementIdentity(args.config)
    audit = audit_logger(args.config.parent / "management-audit.log")
    inspector = UserServiceInspector()
    config = identity.configuration()
    if config.approver_public_key is not None:
        import fcntl
        lock_path = args.config.parent / "management.lock"
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
        owned_file(lock_path, private=True, limit=1)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        RestartManager(identity, inspector).journal(config).interrupt_executions()
    create_management_mcp(identity, inspector, audit).run(transport="streamable-http")


if __name__ == "__main__":
    main()
