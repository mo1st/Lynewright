"""Real management MCP launch flow over a materialized clone with host seams stubbed."""
import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from deployer import management_generation_launch as launch
from deployer import management_service
from deployer.management_config import token_digest
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import ManagementIdentity, create_management_mcp
from deployer.test_managed_generation_supervisor import host
from deployer.test_management_generation_materialize import approved_materializer
from deployer.test_management_materialize_transport import _registry
from deployer.test_management_service import TOKEN, rpc


class TargetRuntime:
    def __init__(self):
        self.calls = []
        self.members = {}

    def assert_no_consumers(self, _volumes, _allowed_ids=frozenset()):
        return None

    def create(self, *, role, volumes, **_kwargs):
        if role == "mcp":
            with sqlite3.connect(Path(volumes["data"]["path"]) / "lynewright.sqlite3") as db:
                assert db.execute("SELECT value FROM startup_probe").fetchone() == ("api started",)
        cid = ("a" if role == "api" else "b") * 64
        self.calls.append(("create", role, cid))
        self.members[cid] = {"role": role, "running": False, "volumes": volumes}
        return cid

    def start(self, cid):
        member = self.members[cid]
        role = member["role"]
        if role == "api":
            with sqlite3.connect(Path(member["volumes"]["data"]["path"]) / "lynewright.sqlite3") as db:
                db.execute("CREATE TABLE startup_probe(value TEXT NOT NULL)")
                db.execute("INSERT INTO startup_probe VALUES('api started')")
        member["running"] = True
        self.calls.append(("start", role, cid))

    def inspect(self, cid, **_kwargs):
        member = self.members[cid]
        return {"container_id": cid, "role": member["role"], "running": member["running"]}

    def readiness(self, cid, role, _key, _nonce):
        stores = launch._store_identities(self.members[cid]["volumes"])
        self.calls.append(("readiness", role, cid))
        return {"role": role, **stores}


def test_signed_launch_mcp_flow_mutates_only_clone_and_reads_back_fresh(approved_materializer, host, monkeypatch):
    state = approved_materializer
    path = state["identity"].path
    data = _registry(state, grant=True)
    data["clients"][0]["token_sha256"] = token_digest(TOKEN)
    data["clients"][0]["generation_launch"] = True
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    state["bound"]["config_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    identity = ManagementIdentity(path)
    config, client = identity.authenticate(TOKEN)
    state["manager"].identity.authenticate = identity.authenticate
    materialization_record = state["manager"].prepare(
        config, client, state["fence_id"], state["snapshot_id"], "target-v3")
    decision = expected_decision(materialization_record["intent"], materialization_record["digest"], "approve")
    state["journal"].decide(client.id, materialization_record["id"], decision,
                             state["key"].sign(canonical(decision)))
    # Materialize the actual SQLite and file clone before constructing the independent MCP service.
    materialized = state["manager"].apply(TOKEN, materialization_record["id"])
    assert materialized["status"] == "materialized"
    source_before = {str(item.relative_to(state["artifact_root"])): hashlib.sha256(item.read_bytes()).hexdigest()
                    for item in state["artifact_root"].rglob("*") if item.is_file()}
    runtime = TargetRuntime()
    endpoints = []

    def endpoint():
        identity = ManagementIdentity(path)

        def materializer_factory(_identity, _snapshots, _fences, _journal_factory):
            return state["manager"]

        def launcher_factory(_identity, materializations, _journal_factory):
            manager = launch.TargetGenerationLauncher(identity, materializations,
                lambda _config: state["journal"], runtime=runtime)

            def binding(config, client, materialization_id, *, verify_content=True, closed_ingress_may_run=False):
                services = manager._authorized(config, client)
                record = (materializations.verify(config, client, materialization_id) if verify_content
                          else materializations.get(config, client, materialization_id))
                parent = record["intent"]
                manifest = (materializations._verify_manifest(config, parent, json.loads(record["evidence"]))
                            if verify_content else None)
                return {"services": services, "materialization": record, "parent": parent,
                    "manifest": manifest, "registration": {}, "target_binding": {},
                    "config_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                    "trust_sha256": launch._sha(canonical({"approver_public_key": config.approver_public_key,
                        "release_public_key": config.release_public_key, "builder_public_key": config.builder_public_key})),
                    "plan_sha256": parent["target_plan_sha256"], "fence_id": parent["fence_id"],
                    "fence_digest": parent["fence_digest"]}

            manager._binding = binding
            endpoints.append(manager)
            return manager

        monkeypatch.setattr(management_service, "TargetStateMaterializer", materializer_factory)
        monkeypatch.setattr(management_service, "TargetGenerationLauncher", launcher_factory)
        monkeypatch.setattr(management_service.RestartManager, "journal",
                            lambda _self, _config: state["journal"])
        monkeypatch.setattr(launch, "_environment", lambda _image, _version, _private=None: {"LYNEWRIGHT_ENV": "production"})
        mcp = create_management_mcp(identity, management_service.UserServiceInspector(),
                                    logging.Logger("target-launch-transport-review"))
        return TestClient(mcp.streamable_http_app(), base_url="https://management.example")

    with endpoint() as client:
        names = {tool["name"] for tool in rpc(client, "", method="tools/list").json()["result"]["tools"]}
        assert {"management.generation_launch_prepare", "management.generation_launch_decide",
                "management.generation_launch_apply", "management.generation_launch_get",
                "management.generation_launch_verify"} <= names
        prepared = rpc(client, "management.generation_launch_prepare", {"materialization_id": materialization_record["id"]})
        assert "structuredContent" in prepared.json()["result"], prepared.text
        record = prepared.json()["result"]["structuredContent"]
        assert record["status"] == "pending"
        decision = expected_decision(record["intent"], record["digest"], "approve")
        signed = rpc(client, "management.generation_launch_decide", {
            "operation_id": record["id"], "choice": "approve",
            "signature_hex": state["key"].sign(canonical(decision)).hex()})
        assert signed.json()["result"]["structuredContent"]["status"] == "approved"

        applied = rpc(client, "management.generation_launch_apply", {"operation_id": record["id"]})
        assert "structuredContent" in applied.json()["result"], applied.text
        result = applied.json()["result"]["structuredContent"]
        assert result["status"] == "verified"
        evidence = json.loads(result["evidence"])
        assert evidence["cutover_authorized"] is False and evidence["source_resume_authorized"] is False
        assert [call[:2] for call in runtime.calls] == [
            ("create", "api"), ("start", "api"), ("readiness", "api"),
            ("create", "mcp"), ("start", "mcp"), ("readiness", "mcp")]
        creates, starts = sum(call[0] == "create" for call in runtime.calls), sum(call[0] == "start" for call in runtime.calls)
        assert (creates, starts) == (2, 2)
        target_db = next(item for item in state["volumes"].created if item["role"] == "data")["path"] / "lynewright.sqlite3"
        with sqlite3.connect(target_db) as db:
            assert db.execute("SELECT value FROM startup_probe").fetchone() == ("api started",)
        source_after = {str(path.relative_to(state["artifact_root"])): hashlib.sha256(path.read_bytes()).hexdigest()
                        for path in state["artifact_root"].rglob("*") if path.is_file()}
        assert source_after == source_before

        duplicate = rpc(client, "management.generation_launch_apply", {"operation_id": record["id"]})
        assert duplicate.json()["result"]["isError"] is True
        assert (sum(call[0] == "create" for call in runtime.calls),
                sum(call[0] == "start" for call in runtime.calls)) == (2, 2)
        readback = rpc(client, "management.generation_launch_get", {"operation_id": record["id"]})
        assert readback.json()["result"]["structuredContent"]["status"] == "verified"

    with endpoint() as fresh:
        verified = rpc(fresh, "management.generation_launch_verify", {"operation_id": record["id"]})
        evidence = verified.json()["result"]["structuredContent"]
        assert evidence["status"] == "verified" and evidence["volume_identity_verified"] is True
        assert evidence["target_content_unchanged"] is False
    assert len(endpoints) == 2
