import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import hashlib

if os.name == "posix":
    from deployer.source_companions import CompanionHosting, CompanionRecoveryError, PYTHON_SOCKET_PROXY
    from deployer.source_control import SourceControl, SourceCommandError
    from deployer.source_runtime_worker import SourceRuntimeWorker
    from execution_contracts.source_runtime import CompanionService


@unittest.skipUnless(os.name == "posix", "Worker uses Unix-domain sockets.")
class RuntimeMountTests(unittest.TestCase):
    def test_runtime_capabilities_count_only_held_reservations(self):
        import json
        with sqlite3.connect(':memory:') as db:
            db.row_factory = sqlite3.Row
            db.execute('CREATE TABLE runtimes(intent_json TEXT,phase TEXT,recovery_held INTEGER)')
            db.executemany('INSERT INTO runtimes VALUES(?,?,?)', [
                (json.dumps({'reserved': 640 * 1024 * 1024}), 'running', 1),
                (json.dumps({'reserved': 128 * 1024 * 1024}), 'needs_attention', 1),
                (json.dumps({'reserved': 512 * 1024 * 1024}), 'creating', 0),
                (json.dumps({'reserved': 256 * 1024 * 1024}), 'stopped', 0)])
            worker = SourceRuntimeWorker.__new__(SourceRuntimeWorker)
            worker.db, worker.worker_id, worker.target = db, 'dw_' + 'a' * 32, 'linux/amd64'
            worker.total_memory, worker.broker_enabled = 1073741824, False
            with patch('deployer.source_runtime_worker.SourceRuntimeIntent.model_validate_json',
                       side_effect=lambda raw: SimpleNamespace(reserved_memory_bytes=json.loads(raw)['reserved'])):
                report = worker.capabilities().model_dump()
            self.assertEqual(report['retained_runtimes'], 2)
            self.assertEqual(report['reserved_memory_bytes'], 768 * 1024 * 1024)
            self.assertEqual(report['held_by_needs_attention'], 1)
            self.assertNotIn('intent_json', report)
            self.assertNotIn('client_id', report)

    def test_builder_capabilities_distinguish_retention_from_execution(self):
        from deployer.source_worker import SourceWorker
        with sqlite3.connect(':memory:') as db:
            db.execute('CREATE TABLE builds(phase TEXT)')
            db.executemany('INSERT INTO builds VALUES(?)', [('reported_built',), ('reported_failed',), ('released',), ('executing',)])
            worker = SourceWorker.__new__(SourceWorker)
            worker.db, worker.worker_id, worker.max_retained = db, 'dw_' + 'a' * 32, 6
            worker.builder = worker.runtime = 'localhost/toolchain@sha256:' + 'b' * 64
            worker.toolchain = {'builder_image': worker.builder, 'runtime_image': worker.runtime,
                'target_platform': 'linux/amd64', 'node_version': '24.22.1', 'npm_version': '11.19.1'}
            worker.max_memory, worker.max_disk = 1073741824, 2000000000
            report = worker.capabilities().model_dump()
            self.assertEqual(report['retained_builds'], 3)
            self.assertEqual(report['max_retained_builds'], 6)
            self.assertEqual(report['active_builds'], 1)

    def test_stop_without_creation_journal_checks_ownership_and_never_starts(self):
        for running in (False, True, "foreign"):
            with self.subTest(running=running), sqlite3.connect(":memory:") as db:
                db.row_factory = sqlite3.Row
                db.execute("CREATE TABLE runtimes(id TEXT PRIMARY KEY,intent_json TEXT,intent_hash TEXT,lease_id TEXT,phase TEXT,recovery_attempts INTEGER DEFAULT 0,recovery_next REAL DEFAULT 0,recovery_held INTEGER DEFAULT 0,recovery_error TEXT DEFAULT '')")
                digest = hashlib.sha256(b"{}").hexdigest()
                build = SimpleNamespace(worker_id="worker", target_platform="linux/amd64", egress_profile="none", credential_refs=[])
                from execution_contracts.mcp_service import TRANSPORT_RECIPE_SHA256
                intent = SimpleNamespace(runtime_id="srt_test", build_intent=build, build_intent_sha256=digest,
                    transport_recipe_sha256=TRANSPORT_RECIPE_SHA256, memory_bytes=128, cpu_millis=100, pids=16,
                    egress_profile="none")
                worker = SourceRuntimeWorker.__new__(SourceRuntimeWorker)
                worker.db, worker.worker_id, worker.target = db, "worker", "linux/amd64"
                worker.active_envelopes = {}
                worker.capabilities = lambda: SimpleNamespace(max_memory_bytes=1024, max_cpu_millis=2000, max_pids=256)
                def inspect(*_args):
                    if running == "foreign":
                        raise RuntimeError("Private runtime ownership or image differs from its journal.")
                    return {"Id": "a"*64, "State": {"Running": True}} if running else None
                worker.inspect = inspect
                commands, observations = [], []
                worker.podman = lambda args: commands.append(args)
                worker.observe = lambda row, state, **kwargs: observations.append(state)
                envelope = {"intent": {}, "intent_hash": digest, "lease_id": "lease", "action": "stop"}
                with patch("deployer.source_runtime_worker.SourceRuntimeIntent.model_validate", return_value=intent), \
                     patch("deployer.source_runtime_worker.canonical_json", return_value="{}"):
                    if running == "foreign":
                        with self.assertRaisesRegex(RuntimeError, "ownership"):
                            worker.apply(envelope)
                        self.assertEqual(db.execute("SELECT COUNT(*) FROM runtimes").fetchone()[0], 0)
                        self.assertEqual(commands, [])
                    else:
                        worker.apply(envelope)
                        self.assertEqual(db.execute("SELECT phase FROM runtimes").fetchone()[0], "stopped")
                        self.assertEqual(observations, ["stopped"])
                        self.assertEqual(commands, [["rm", "--force", "--volumes", "a"*64]] if running else [])

    def test_command_diagnostics_capture_stderr_without_corrupting_stdout(self):
        control = SourceControl.__new__(SourceControl)
        control.stopping = False
        output = control.command([sys.executable, "-c", "import sys,json; print('warning',file=sys.stderr); print(json.dumps({'ok': True}))"])
        self.assertEqual(output.strip(), b'{"ok": true}')
        combined = control.command([sys.executable, "-c", "import sys; print('stderr evidence',file=sys.stderr)"], merge_output=True)
        self.assertIn(b"stderr evidence", combined)
        with self.assertRaises(SourceCommandError) as caught:
            control.command([sys.executable, "-c", "import sys; print('synthetic startup failure',file=sys.stderr); sys.exit(1)"])
        self.assertIn(b"synthetic startup failure", caught.exception.output_preview)

    def test_worker_diagnostic_redacts_local_token_and_generated_secrets(self):
        with tempfile.TemporaryDirectory() as temporary:
            worker = SourceRuntimeWorker.__new__(SourceRuntimeWorker)
            worker.root, worker.token = Path(temporary), "dwt_private_worker_value"
            worker.inspect = lambda *_args: None
            worker.companions = SimpleNamespace(name=lambda *_args: "owned-companion", inspect=lambda *_args: None)
            configuration = SimpleNamespace(content='secret_key: "${managed_random_secret}"')
            service = SimpleNamespace(name="search", files=[configuration])
            intent = SimpleNamespace(runtime_id="srt_" + "1" * 32, companions=[service])
            config = worker.root / intent.runtime_id / "config-search/0"
            config.parent.mkdir(parents=True)
            secret = "a" * 64
            config.write_text('secret_key: "' + secret + '"')
            detail = worker.failure_detail(intent, "approved-hash", f"failure {secret} {worker.token}")
            self.assertNotIn(secret, detail)
            self.assertNotIn(worker.token, detail)
            self.assertIn("failure", detail)

    def test_exited_container_logs_are_bounded_and_use_only_the_owned_name(self):
        worker = SourceRuntimeWorker.__new__(SourceRuntimeWorker)
        worker.token = "dwt_private_worker_value"
        worker.inspect = lambda *_args: {"State": {"Running": False, "Status": "exited", "ExitCode": 1}}
        commands = []
        worker.podman = lambda args, **_kwargs: commands.append(args) or b"x" * 2000 + b"\nModuleNotFoundError: missing dependency"
        intent = SimpleNamespace(runtime_id="srt_" + "1" * 32, companions=[])
        detail = worker.failure_detail(intent, "approved-hash")
        self.assertIn("ModuleNotFoundError", detail)
        self.assertLess(len(detail), 1400)
        self.assertEqual(commands, [["logs", "--tail=20", worker.name(intent)]])

    def test_only_explicit_temporary_mounts_are_writable_and_cleanup_is_scoped(self):
        with tempfile.TemporaryDirectory() as temporary, sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            commands = []
            worker = SimpleNamespace(root=Path(temporary), db=db,
                check_runtime_lease=lambda *_a, **_kw: None,
                podman=lambda args, **_kw: commands.append(args) or b"")
            hosting = CompanionHosting(worker)
            hosting.image = lambda *_args: "sha256:" + "a" * 64
            service = CompanionService(name="search", image="docker.io/acme/search@sha256:" + "b" * 64,
                port=8080, user="12345:12345", temporary_paths=["/var/cache/search"])
            intent = SimpleNamespace(runtime_id="srt_" + "1" * 32, companions=[service])
            hosting.provision(intent, "c" * 64)
            for command in commands:
                if command[0] in {"run", "create"}:
                    self.assertIn("--image-volume=ignore", command)
            create = next(command for command in commands if command[0] == "create")
            self.assertIn("--tmpfs=/var/cache/search:rw,nosuid,nodev,size=67108864,mode=1777", create)
            self.assertIn("--log-driver=k8s-file", create)
            self.assertIn("--log-opt=max-size=1048576", create)
            hosting.inspect = lambda *_args: {"Id": "a"*64, "State": {"Running": False}}
            hosting.collect = lambda: None
            hosting.stop(intent, "c" * 64)
            self.assertEqual(commands[-1], ["rm", "--force", "a"*64])
            self.assertEqual(db.execute("SELECT state FROM companions").fetchone()[0], "stopped")

    def test_companion_recovery_starts_only_the_verified_existing_container(self):
        with tempfile.TemporaryDirectory() as temporary, sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            commands = []
            worker = SimpleNamespace(root=Path(temporary), db=db, podman=lambda args, **_kw: commands.append(args), check_runtime_lease=lambda *_args, **_kwargs: None)
            hosting = CompanionHosting(worker)
            service = CompanionService(name="search", image="docker.io/acme/search@sha256:" + "b" * 64, port=8080)
            intent = SimpleNamespace(runtime_id="srt_" + "1" * 32, companions=[service])
            db.execute("INSERT INTO companions(runtime_id,name,intent_hash,image_id,state) VALUES(?,?,?,?,?)",
                       (intent.runtime_id, service.name, "c" * 64, "sha256:" + "a" * 64, "started"))
            hosting.inspect = lambda *_args: {"Id": "d" * 64, "State": {"Running": False}}
            hosting.recover(intent, "c" * 64)
            self.assertEqual(commands, [
                ["start", "d" * 64],
                ["exec", "--detach", "d" * 64, service.python, "-I", "-c", PYTHON_SOCKET_PROXY],
            ])

    def test_companion_proxy_failure_is_retried_after_container_starts(self):
        with sqlite3.connect(":memory:") as db:
            db.row_factory = sqlite3.Row
            state = {"running": False, "fail_exec": True}
            commands = []
            def podman(args, **_kwargs):
                commands.append(args)
                if args[0] == "start": state["running"] = True
                if args[0] == "exec" and state["fail_exec"]:
                    state["fail_exec"] = False
                    raise RuntimeError("proxy failed")
            worker = SimpleNamespace(db=db, podman=podman, check_runtime_lease=lambda *_args, **_kwargs: None)
            hosting = CompanionHosting(worker)
            service = CompanionService(name="search", image="docker.io/acme/search@sha256:" + "b" * 64, port=8080)
            intent = SimpleNamespace(runtime_id="srt_" + "1" * 32, companions=[service])
            db.execute("INSERT INTO companions(runtime_id,name,intent_hash,image_id,state) VALUES(?,?,?,?,?)",
                       (intent.runtime_id, service.name, "c" * 64, "sha256:" + "a" * 64, "started"))
            hosting.inspect = lambda *_args: {"Id": "d" * 64, "State": {"Running": state["running"]}}
            with self.assertRaises(CompanionRecoveryError):
                hosting.recover(intent, "c" * 64)
            self.assertEqual(db.execute("SELECT state FROM companions").fetchone()[0], "recovering")
            hosting.recover(intent, "c" * 64)
            self.assertEqual(db.execute("SELECT state FROM companions").fetchone()[0], "started")
            self.assertEqual(sum(command[0] == "start" for command in commands), 1)
            self.assertEqual(sum(command[0] == "exec" for command in commands), 2)


if __name__ == "__main__":
    unittest.main()
