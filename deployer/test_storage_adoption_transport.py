"""Fresh authenticated MCP flow; signing keys and hosts are disposable fixtures."""
import json
import logging
import sys
import time

import pytest
from cryptography.hazmat.primitives import serialization
from starlette.testclient import TestClient

from deployer.management_config import ManagementClient
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import create_management_mcp
from deployer.management_storage_identity import StorageIdentityInspector
from deployer.test_management_storage_adoption import adoption
from deployer.test_management_generation import installed
from deployer.test_management_service import TOKEN, Inspector, rpc


@pytest.mark.parametrize('granted', [False, True])
def test_mcp_attestation_has_its_own_grant_and_no_host_permission(adoption, monkeypatch, granted):
    env = adoption
    flags = [name for name, field in ManagementClient.model_fields.items() if field.annotation is bool and name != 'enabled']
    for client in env['data']['clients']:
        client.update({name: False for name in flags})
    env['data']['clients'][0]['storage_identity_adopt'] = granted
    env['save']()
    monkeypatch.setattr(StorageIdentityInspector, 'inspect', lambda _, token: env['manager'].inspector.inspect(token))
    mcp = create_management_mcp(env['identity'], Inspector(), logging.Logger('test-storage-attestation'))
    with TestClient(mcp.streamable_http_app(), base_url='https://management.example') as http:
        tools = rpc(http, '', method='tools/list').json()['result']['tools']
        names = {item['name'] for item in tools}
        assert ('management.storage_attestation_prepare' in names) is granted
        assert ('management.storage_migration_preflight' in names) is granted
        context = rpc(http, 'management.context').json()['result']['structuredContent']
        assert ('management:storage:attest' in context['permissions']) is granted
        assert context['host_actions_enabled'] is False
        if not granted:
            assert rpc(http, 'management.storage_attestation_prepare').json()['result'].get('isError') is True
            return
        record = rpc(http, 'management.storage_attestation_prepare').json()['result']['structuredContent']
        decision = expected_decision(record['intent'], record['digest'], 'approve')
        signature = env['key'].sign(canonical(decision)).hex()
        approved = rpc(http, 'management.storage_attestation_decide', {
            'operation_id': record['id'], 'choice': 'approve', 'signature_hex': signature}).json()['result']['structuredContent']
        assert approved['status'] == 'approved'
        result = rpc(http, 'management.storage_attestation_apply', {'operation_id': record['id']}).json()['result']['structuredContent']
        assert result['status'] == 'adopted_not_active' and result['activation_authorized'] is False
        replay = rpc(http, 'management.storage_attestation_apply', {'operation_id': record['id']}).json()['result']['structuredContent']
        assert replay['digest'] == result['digest'] and replay['status'] == 'adopted_not_active'
        preflight = rpc(http, 'management.storage_migration_preflight', {'attestation_id': record['id']}).json()['result']['structuredContent']
        assert preflight['status'] == 'source_blocked'
        assert preflight['blockers'] == ['signed_source_fence_required']
        assert preflight['attestation_sha256'] == record['digest'] and preflight['activation_authorized'] is False
    fresh = create_management_mcp(env['identity'], Inspector(), logging.Logger('test-storage-fresh-session'))
    with TestClient(fresh.streamable_http_app(), base_url='https://management.example') as http:
        readback = rpc(http, 'management.storage_attestation_reconcile', {'operation_id': record['id']}).json()['result']['structuredContent']
        assert readback['status'] == 'adopted_not_active' and readback['replayed'] is False


def test_remapped_source_can_claim_fence_and_read_it_back_over_mcp(adoption, monkeypatch):
    import copy
    from deployer import management_storage_migration as migration

    env = adoption
    env["data"]["clients"][0]["generation_fence"] = True
    env["data"]["clients"][0]["generation_snapshot"] = True
    env["data"]["clients"][0].update(generation_materialize=True, generation_launch=True, generation_target_retire=True)
    env["data"]["snapshot_stores"] = [
        {"volume": "lynewright-data", "name": "lynewright.sqlite3", "kind": "sqlite"},
        {"volume": "lynewright-data", "name": "media", "kind": "files"},
        {"volume": "lynewright-packages", "name": "packages", "kind": "files"},
    ]
    env["save"]()
    preview = copy.deepcopy(env["inspector"].inspect(TOKEN))
    monkeypatch.setattr(StorageIdentityInspector, "inspect", lambda _, token: preview)
    monkeypatch.setattr(env["inspector"], "inspect", lambda _: preview)
    manager = migration.MigrationFenceManager(env["manager"])
    record = env["manager"].prepare(TOKEN)
    decision = expected_decision(record["intent"], record["digest"], "approve")
    env["journal"].decide("operator", record["id"], decision, env["key"].sign(canonical(decision)))
    env["manager"].apply(TOKEN, record["id"])
    preview["preview"]["volumes"][0].update(observed_v1="f" * 64, legacy_matches=False)
    observed = {"contract_sha256": migration.sha(migration.contract_value(env["identity"].configuration())),
                "members": {member.container_id: {"running": False}
                            for member in env["identity"].configuration().generation.members}}
    def observe(config, anchor, remapped):
        assert remapped
        if any(item["running"] for item in observed["members"].values()):
            raise ValueError("Source started")
        return observed
    monkeypatch.setattr(migration, "_observe_stopped", observe)

    def endpoint():
        mcp = create_management_mcp(env["identity"], Inspector(), logging.Logger("migration-fence"))
        return TestClient(mcp.streamable_http_app(), base_url="https://management.example")

    with endpoint() as http:
        response = rpc(http, "management.storage_migration_fence_prepare", {"attestation_id": record["id"]})
        pending = response.json()["result"]["structuredContent"]
        assert pending["intent"]["attestation_sha256"] == record["digest"]
        decision = expected_decision(pending["intent"], pending["digest"], "approve")
        signature = env["key"].sign(canonical(decision)).hex()
        approved = rpc(http, "management.storage_migration_fence_decide", {
            "operation_id": pending["id"], "choice": "approve", "signature_hex": signature})
        assert approved.json()["result"]["structuredContent"]["status"] == "approved"
        with pytest.raises(ValueError, match="dedicated atomic path"):
            env["journal"].claim("operator", pending["id"])
        competing = manager.prepare(TOKEN, record["id"])
        decision = expected_decision(competing["intent"], competing["digest"], "approve")
        manager.decide(TOKEN, competing["id"], "approve", env["key"].sign(canonical(decision)).hex())
        with monkeypatch.context() as expired:
            expired.setattr(migration.time, "time", lambda: pending["intent"]["expires_at"] + 1)
            with pytest.raises(ValueError, match="Signed parent operation changed"):
                manager.apply(TOKEN, pending["id"])
        member = next(iter(observed["members"].values()))
        member["running"] = True
        with pytest.raises(ValueError, match="Source started"):
            manager.apply(TOKEN, pending["id"])
        with env["journal"]._db() as db:
            assert db.execute("SELECT count(*) FROM service_claims").fetchone()[0] == 0
        member["running"] = False
        args = {"operation_id": pending["id"]}
        for _ in range(2):
            result = rpc(http, "management.storage_migration_fence_apply", args).json()["result"]["structuredContent"]
            assert result["status"] == "fenced"
            assert json.loads(result["evidence"])["host_actions_performed"] is False
        with pytest.raises(ValueError, match="services are already claimed"):
            manager.apply(TOKEN, competing["id"])

    with endpoint() as fresh:
        retained = rpc(fresh, "management.storage_migration_fence_get", args).json()["result"]["structuredContent"]
        assert retained["digest"] == pending["digest"]
        preflight = rpc(fresh, "management.storage_migration_preflight", {
            "attestation_id": record["id"], "fence_id": pending["id"]}).json()["result"]["structuredContent"]
        assert preflight["status"] == "source_verified" and preflight["activation_authorized"] is False
        from deployer import management_storage_activation_adapter as adapter
        contract = {"generation_contract_sha256": observed["contract_sha256"],
                    "observation_sha256": migration.sha(observed), "stores": env["data"]["snapshot_stores"],
                    "volume_identity": {"lynewright-data": "d" * 64, "lynewright-packages": "e" * 64},
                    "database_file_identity_sha256": "a" * 64, "adapter_sha256": adapter.ADAPTER_SHA256,
                    "snapshot_adapter_sha256": adapter.snapshots._ADAPTER_SHA256, "policy": adapter.POLICY}
        monkeypatch.setattr(adapter, "source_contract", lambda *_: contract)
        captured = {}

        def capture(path, config, operation_id, fence_id, signed_contract, host, guard):
            import hashlib
            import sqlite3
            assert not captured
            assert signed_contract == contract
            guard()
            root = path.parent / "generation-snapshots"
            root.mkdir(mode=0o700)
            artifact = root / operation_id
            artifact.mkdir(mode=0o700)
            database = artifact / "state.sqlite3"
            with sqlite3.connect(database) as db:
                db.execute("CREATE TABLE preserved (value TEXT)")
                db.execute("INSERT INTO preserved VALUES ('legacy copy')")
            database.chmod(0o600)
            stores = []
            for volume, name in (("lynewright-data", "media"), ("lynewright-packages", "packages")):
                (artifact / volume).mkdir(mode=0o700)
                (artifact / volume / name).mkdir(mode=0o700)
                stores.append({"volume": volume, "name": name, "entries": [[".", None, None]]})
            manifest = canonical({"storage_identity_protocol": adapter.snapshots._EXT4_IDENTITY,
                                  "database_sha256": hashlib.sha256(database.read_bytes()).hexdigest(), "stores": stores})
            (artifact / "manifest.json").write_bytes(manifest)
            (artifact / "manifest.json").chmod(0o600)
            captured.update(operation_id=operation_id, fence_id=fence_id,
                            snapshot_contract_sha256=migration.sha(signed_contract), cutover_authorized=False,
                            manifest_sha256=hashlib.sha256(manifest).hexdigest(),
                            total_bytes=database.stat().st_size, file_count=2)
            raise RuntimeError("Lost reply after receipt publication")

        monkeypatch.setattr(adapter, "capture_v2", capture)
        def read(path, operation_id, fence_id, signed_contract):
            if captured.get("operation_id") != operation_id:
                raise adapter.StageReceiptMissing("No staging receipt")
            return captured
        monkeypatch.setattr(adapter, "read_v2", read)

        def approve(prefix, request):
            result = rpc(fresh, prefix + "_prepare", request).json()["result"]
            operation = result["structuredContent"]
            decision = expected_decision(operation["intent"], operation["digest"], "approve")
            args = {"operation_id": operation["id"], "choice": "approve",
                    "signature_hex": env["key"].sign(canonical(decision)).hex()}
            assert rpc(fresh, prefix + "_decide", args).json()["result"]["structuredContent"]["status"] == "approved"
            return {"operation_id": operation["id"]}

        stage = "management.storage_migration_stage"
        release = "management.storage_migration_fence_release"
        fence = {"fence_id": pending["id"]}
        release_args = approve(release, fence)
        stage_args = approve(stage, fence)
        assert rpc(fresh, stage + "_apply", stage_args).json()["result"]["isError"] is True
        assert rpc(fresh, release + "_apply", release_args).json()["result"]["isError"] is True
        assert rpc(fresh, stage + "_apply", stage_args).json()["result"]["isError"] is True
        reconciled = rpc(fresh, stage + "_reconcile", stage_args).json()["result"]["structuredContent"]
        assert reconciled["status"] == "captured"

        def failed_capture(*_):
            raise ValueError("Source file changed")
        monkeypatch.setattr(adapter, "capture_v2", failed_capture)
        failed_args = approve(stage, fence)
        assert rpc(fresh, stage + "_apply", failed_args).json()["result"]["isError"] is True
        assert rpc(fresh, stage + "_get", failed_args).json()["result"]["structuredContent"]["status"] == "failed"

        crash_args = approve(stage, fence)
        from deployer.management_readiness_refresh import ReadinessRefreshManager
        with ReadinessRefreshManager._operation_lock(env["path"].parent, crash_args["operation_id"]):
            env["journal"].claim_migration_stage("operator", crash_args["operation_id"])
            assert rpc(fresh, stage + "_reconcile", crash_args).json()["result"]["isError"] is True
        assert rpc(fresh, stage + "_reconcile", crash_args).json()["result"]["structuredContent"]["status"] == "failed"

        from types import SimpleNamespace
        import hashlib
        from backend.app import storage_identity
        from deployer import management_generation_launch as launch, management_generation_recovery as recovery
        from deployer import management_storage_target as target
        from deployer.management_generation_materialize import TargetStateMaterializer
        from deployer.test_management_generation_materialize import FakeTargetVolumes
        from deployer.test_management_generation_recovery import Runtime

        release_identity = {"kind": "target", "bundle_id": "7" * 64, "installation_id": "test",
                            "target_version": "v2", "image_id": "sha256:" + "8" * 64,
                            "schema_effect": "none", "artifact_digest": "sha256:" + "9" * 64}
        monkeypatch.setattr(migration.supervisor, "_verify_target_release",
                            lambda *_args, **_kwargs: SimpleNamespace(**release_identity, model_dump=lambda: release_identity))
        monkeypatch.setattr(migration.supervisor, "baseline_release_identity",
                            lambda *_: SimpleNamespace(artifact_digest="sha256:" + "a" * 64))
        monkeypatch.setattr(target, "_launch_environment", lambda *_: {})
        monkeypatch.setattr(launch, "_environment", lambda *_: {})
        monkeypatch.setattr(recovery, "_environment", lambda *_: {})
        monkeypatch.setattr(migration.supervisor, "_configuration",
                            lambda *_: (env["path"], "b" * 64, {"LYNEWRIGHT_MANAGED_READINESS_KEY": "test"}))
        monkeypatch.setattr(storage_identity, "identity_digest",
                            lambda path: hashlib.sha256(str(path.stat().st_ino).encode()).hexdigest())
        volumes = FakeTargetVolumes(env["path"].parent / "private-target-volumes")
        materializer = TargetStateMaterializer(env["identity"], None, None, lambda _: env["journal"], host=volumes)
        config, client = env["identity"].authenticate(TOKEN)

        def approve_record(value):
            decision = expected_decision(value["intent"], value["digest"], "approve")
            return env["journal"].decide(client.id, value["id"], decision, env["key"].sign(canonical(decision)))

        clone = approve_record(materializer.prepare(config, client, pending["id"], stage_args["operation_id"],
                                                    "target-v3", release_identity["bundle_id"]))
        assert materializer.apply(TOKEN, clone["id"])["status"] == "materialized"
        runtime = Runtime()
        launcher = launch.TargetGenerationLauncher(env["identity"], materializer, lambda _: env["journal"], runtime)
        launch_record = approve_record(launcher.prepare(config, client, clone["id"]))
        assert launcher.apply(TOKEN, launch_record["id"])["status"] == "verified"
        assert launcher.verify(config, client, launch_record["id"])["cutover_authorized"] is False
        assert rpc(fresh, release + "_apply", release_args).json()["result"]["isError"] is True

        def stop(args, **kwargs):
            assert args[:2] == ["stop", "--time=30"]
            runtime.running[args[2]] = False
        monkeypatch.setattr(migration.supervisor, "_run", stop)
        recover = recovery.GenerationRecoveryManager(env["identity"], None, launcher, lambda _: env["journal"])
        retire = approve_record(recover.prepare_retire(config, client, launch_record["id"]))
        assert recover.apply(TOKEN, retire["id"], "generation_target_retire")["status"] == "verified"
        assert rpc(fresh, release + "_apply", release_args).json()["result"]["structuredContent"]["status"] == "released"
        assert rpc(fresh, release + "_get", release_args).json()["result"]["structuredContent"]["status"] == "released"
        assert rpc(fresh, stage + "_get", stage_args).json()["result"]["structuredContent"]["status"] == "captured"


def test_offline_signer_binds_key_policy_and_fresh_expiry(adoption, monkeypatch, tmp_path, capsys):
    from deployer import management_sign
    record = adoption['manager'].prepare(TOKEN)
    request = tmp_path / 'request.json'
    request.write_text(json.dumps(record))
    private = tmp_path / 'disposable-test-key.pem'
    private.write_bytes(adoption['key'].private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                     serialization.BestAvailableEncryption(b'test-only-passphrase')))
    monkeypatch.setattr(sys, 'argv', ['management_sign', str(request), str(private)])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: True)
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: True)
    monkeypatch.setattr('builtins.input', lambda _: 'approve')
    monkeypatch.setattr(management_sign.getpass, 'getpass', lambda _: 'test-only-passphrase')
    management_sign.main()
    output = capsys.readouterr().out
    assert 'inactive record' in output and 'No live records' in output
    decision = json.loads(output.splitlines()[-1])
    adoption['key'].public_key().verify(bytes.fromhex(decision['signature_hex']),
        canonical(expected_decision(record['intent'], record['digest'], 'approve')))
    # A request that expires during the human interaction must not be signed.
    future = record['intent']['expires_at'] + 1
    monkeypatch.setattr('builtins.input', lambda _: (monkeypatch.setattr(management_sign.time, 'time', lambda: future), 'approve')[1])
    with pytest.raises(SystemExit, match='expiry changed'):
        management_sign.main()


@pytest.mark.parametrize('protocol', ['device-inode.v1', 'lynewright.ext4-storage-object.v2'])
def test_mcp_context_explains_unsupported_storage_consumers_before_approval(adoption, protocol):
    env = adoption
    env['data']['generation']['storage_identity_protocol'] = protocol
    env['data']['clients'][0]['storage_identity_adopt'] = False
    env['save']()
    mcp = create_management_mcp(env['identity'], Inspector(), logging.Logger('test-storage-capabilities'))
    with TestClient(mcp.streamable_http_app(), base_url='https://management.example') as http:
        context = rpc(http, 'management.context').json()['result']['structuredContent']
    assert context['storage_identity_protocol'] == protocol
    assert context['unsupported_storage_operations'] == (
        [] if protocol == 'device-inode.v1' else ['migration_activation']
    )
