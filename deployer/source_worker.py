"""Durable, rootless offline source builder using the existing worker enrollment."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import sqlite3
import tarfile
import time
import urllib.error

from execution_contracts import NodeMcpBuildIntent, SourceBuildResult, SourceBuildWorkerCapabilities, canonical_json
from execution_contracts.node_recipe import BUILD_SCRIPT, RECIPE_SHA256, RECIPE_VERSION, RUNTIME_CONTAINERFILE
from execution_contracts.source_build import assert_source_build_worker_compatible
from .host_resources import host_ceilings
from execution_contracts.source_inputs import SourceInputError, assert_build_memory_compatible, verify_build_inputs, inspect_runtime_artifact
from .source_control import SourceControl, SourceCommandError
from . import pacing

SLOT_PHASES_HELD = frozenset({"claimed", "executing", "packaging", "built", "reported_built", "releasing"})
# "released" is excluded: release() marks a build released only after its image was removed, and
# released rows are never deleted, so checking them would grow without bound.
SLOT_PHASES_CHECKED = frozenset({"failed", "reported_failed", "cancelled", "release_unacknowledged"})
SLOT_IMAGE_CHECK_LIMIT = 16
SLOT_IMAGE_CHECK_TIMEOUT_SECONDS = 10
SLOT_IMAGE_CACHE_SECONDS = 60


class SourceWorker(SourceControl):
    def __init__(self):
        super().__init__()
        if platform.system() != "Linux" or os.geteuid() == 0:
            raise RuntimeError("Source worker requires a non-root Linux account.")
        raw = os.environ.get("LYNEWRIGHT_SOURCE_WORKER_DATA_DIR", "")
        self.root = Path(raw)
        if not raw or not self.root.is_absolute() or any(value in raw for value in (",", ":", '"', "\n", "\r")):
            raise RuntimeError("Source worker requires a private absolute data directory.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise RuntimeError("Source worker directory must be owned by this account with mode 0700.")
        import fcntl
        fd = os.open(self.root / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "a+b")
        if os.fstat(fd).st_nlink != 1:
            raise RuntimeError("Source worker lock is not private.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.worker_id = os.environ.get("LYNEWRIGHT_SOURCE_WORKER_ID", "")
        if not re.fullmatch(r"dw_[a-f0-9]{32}", self.worker_id):
            raise RuntimeError("Configured enrolled source worker ID is required.")
        self.builder = os.environ.get("LYNEWRIGHT_SOURCE_BUILDER_IMAGE", "")
        self.runtime = os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_IMAGE", self.builder)
        self.max_memory = int(os.environ.get("LYNEWRIGHT_SOURCE_MAX_MEMORY_BYTES", "1073741824"))
        self.max_disk = int(os.environ.get("LYNEWRIGHT_SOURCE_MAX_DISK_BYTES", "2000000000"))
        self.max_retained = int(os.environ.get("LYNEWRIGHT_SOURCE_MAX_RETAINED_BUILDS", "4"))
        if not 1 <= self.max_retained <= 16:
            raise RuntimeError("Source image retention bound must be between 1 and 16.")
        self.db = sqlite3.connect(self.root / "source-builds.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS builds(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,lease_id TEXT NOT NULL,phase TEXT NOT NULL,artifact_json TEXT NOT NULL DEFAULT '{}',result_json TEXT NOT NULL DEFAULT '{}')")
        self.db.commit()
        self.toolchain = self.probe_toolchain()
        self.verify_batch_flags(self.builder)
        self.capabilities()  # Reject invalid operator limits before polling work.

    def podman(self, args: list[str], **kwargs):
        return self.command(["podman", *args], **kwargs)

    def probe_toolchain(self) -> dict:
        info = json.loads(self.podman(["info", "--format=json"]))
        if not info.get("host", {}).get("security", {}).get("rootless") or info.get("host", {}).get("cgroupVersion") != "v2":
            raise RuntimeError("Rootless Podman and cgroup v2 are required.")
        target = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}.get(platform.machine())
        if target is None:
            raise RuntimeError("Unsupported source worker architecture.")
        for image in {self.builder, self.runtime}:
            from execution_contracts.source_build import IMAGE_DIGEST
            if not re.fullmatch(IMAGE_DIGEST, image):
                raise RuntimeError("Source images must be preloaded, digest-pinned references.")
            value = json.loads(self.podman(["image", "inspect", "--format=json", image]))[0]
            if value.get("Os") != "linux" or value.get("Architecture") != target.split("/")[1]:
                raise RuntimeError("Source image platform differs from the worker.")
        probe = "import json,os,subprocess,sys; from pathlib import Path; assert sys.version_info >= (3,12); s=os.statvfs('/work'); print(json.dumps({'quota':s.f_blocks*s.f_frsize,'memory':Path('/sys/fs/cgroup/memory.max').read_text().strip(),'pids':Path('/sys/fs/cgroup/pids.max').read_text().strip(),'cpu':Path('/sys/fs/cgroup/cpu.max').read_text().strip(),'node':subprocess.check_output(['node','--version']).decode().strip().lstrip('v'),'npm':subprocess.check_output(['npm','--version']).decode().strip()}))"
        value = json.loads(self.podman(["run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=268435456", "--cpus=0.5", "--pids-limit=32", "--user=10001:10001",
            "--tmpfs=/work:rw,nosuid,nodev,size=16777216,mode=1777", "--env=HOME=/work",
            "--entrypoint=python", self.builder, "-I", "-c", probe]))
        if not 0 < value["quota"] <= 16_777_216:
            raise RuntimeError("A real per-build tmpfs quota could not be verified.")
        cpu = value["cpu"].split()
        if value["memory"] == "max" or value["pids"] == "max" or cpu[0] == "max" or int(value["memory"]) > 268_435_456 or int(value["pids"]) > 32 or int(cpu[0]) / int(cpu[1]) > 0.5:
            raise RuntimeError("The worker cannot enforce build memory, CPU or process limits.")
        runtime_node = self.podman(["run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=134217728", "--pids-limit=16", "--user=10001:10001",
            "--entrypoint=node", self.runtime, "--version"]).decode().strip().lstrip("v")
        if runtime_node != value["node"]:
            raise RuntimeError("Builder and runtime Node versions differ.")
        return {"target_platform": target, "node_version": value["node"], "npm_version": value["npm"],
                "builder_image": self.builder, "runtime_image": self.runtime}

    def capabilities(self) -> SourceBuildWorkerCapabilities:
        retained = self._slot_holding_count()
        active=self.db.execute("SELECT COUNT(*) FROM builds WHERE phase IN ('claimed','executing','packaging')").fetchone()[0]
        ceilings = host_ceilings(disk_path=getattr(self, "root", None), floor_container_memory=self.max_memory, floor_total_memory=self.max_memory,
            floor_cpu_millis=2000, floor_image_bytes=1_048_576, floor_build_disk=self.max_disk)
        return SourceBuildWorkerCapabilities.model_validate({
            "worker_id": self.worker_id, "observed_at": int(time.time()),
            "source_build_enabled": retained < self.max_retained,
            "source_derivation_supported": True,
            "recipe_versions": [RECIPE_VERSION], "recipe_sha256_digests": [RECIPE_SHA256],
            "platforms": [self.toolchain["target_platform"]], "transports": ["mcp_http", "mcp_stdio"],
            "builder_images": [self.builder], "runtime_images": [self.runtime], "toolchains": [self.toolchain],
            "rootless_podman": True, "cgroup_v2": True, "offline_build_network": True, "enforceable_storage_quota": True,
            "max_concurrent_builds": 1, "active_builds": active,
            "retained_builds": retained, "max_retained_builds": self.max_retained,
            # max_* are enforced host ceilings; default_* are the operator's
            # starting limits that Lynewright resource settings can change.
            "max_cpu_millis": ceilings.cpu_millis, "max_memory_bytes": ceilings.container_memory_bytes,
            "max_pids": 256, "max_build_disk_bytes": ceilings.build_disk_bytes, "max_build_timeout_seconds": 3600,
            "default_cpu_millis": 2000, "default_memory_bytes": self.max_memory,
            "default_build_disk_bytes": self.max_disk, "default_build_timeout_seconds": 900,
            "host_memory_bytes": ceilings.host_memory_bytes, "host_reserved_memory_bytes": ceilings.reserved_memory_bytes,
            "host_cpu_millis": ceilings.host_cpu_millis,
        })

    def report_capabilities(self) -> float:
        """Post capabilities when they changed or are due for a refresh; return
        the seconds until the next refresh is owed."""
        report = self.capabilities().model_dump(mode="json")
        gate = self.__dict__.setdefault("_capabilities_sent", pacing.Refresh())
        value = pacing.fingerprint(report, ignore=("observed_at",))
        interval = pacing.build_capabilities_refresh_seconds()
        if gate.due(value, interval):
            self.request("/api/deployer/v1/source-capabilities", report)
            gate.sent(value)
        return gate.remaining(interval)

    def _invalidate_slot_image_cache(self, build_id: str) -> None:
        getattr(self, "_slot_image_exists_cache", {}).pop(build_id, None)

    def _slot_holding_count(self) -> int:
        """Count builds retaining an image or still in a phase that owns capacity."""
        counts = {row[0]: row[1] for row in self.db.execute(
            "SELECT phase,COUNT(*) AS phase_count FROM builds GROUP BY phase"
        )}
        retained = sum(counts.get(phase, 0) for phase in SLOT_PHASES_HELD)
        checked_phases = SLOT_PHASES_CHECKED
        known_phases = SLOT_PHASES_HELD | checked_phases | {"released"}
        # An unrecognized phase may still represent work or an owned image.
        retained += sum(count for phase, count in counts.items() if phase not in known_phases)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(builds)")}
        if "id" not in columns:
            # A damaged/minimal journal cannot check image tags; keep candidate
            # failures held, while a recorded release remains non-retained.
            return retained + sum(
                counts.get(phase, 0) for phase in checked_phases if phase != "released"
            )

        candidates = self.db.execute(
            "SELECT id FROM builds WHERE phase IN ('failed','reported_failed','cancelled','release_unacknowledged') ORDER BY id"
        ).fetchall()
        cache = getattr(self, "_slot_image_exists_cache", None)
        if cache is None:
            cache = self._slot_image_exists_cache = {}
        now = time.monotonic()
        checked = 0
        not_cached = object()
        for row in candidates:
            build_id = row[0]
            cached = cache.get(build_id)
            exists = cached[1] if cached and now - cached[0] < SLOT_IMAGE_CACHE_SECONDS else not_cached
            if exists is not_cached and checked < SLOT_IMAGE_CHECK_LIMIT:
                checked += 1
                try:
                    self.podman(
                        ["image", "exists", "localhost/lynewright-source:" + build_id],
                        timeout=SLOT_IMAGE_CHECK_TIMEOUT_SECONDS,
                        max_output=4096,
                    )
                    exists = True
                except SourceCommandError as exc:
                    exists = False if exc.returncode == 1 else None
                except Exception:
                    exists = None
                cache[build_id] = (now, exists)
            elif exists is not_cached:
                exists = None
            if exists is not False:
                # Missing or uncertain Podman results fail closed.
                retained += 1
        return retained

    @staticmethod
    def name(intent):
        return "lw-source-build-" + intent.build_id.removeprefix("bld_")

    def image(self, intent, digest):
        raw = self.podman(["image", "inspect", "--format=json", "localhost/lynewright-source:" + intent.build_id])
        value = json.loads(raw)[0]
        labels = value.get("Labels") or {}
        if labels.get("lynewright.source.intent") != digest:
            raise RuntimeError("Source image ownership label changed.")
        return value["Id"] if value["Id"].startswith("sha256:") else "sha256:" + value["Id"]

    def remove_owned_container(self, intent, digest):
        # Refuse cleanup if a same-named resource has another owner or intent.
        try:
            self.podman(["container", "exists", self.name(intent)])
        except SourceCommandError as exc:
            if exc.returncode == 1:
                return
            raise
        value = json.loads(self.podman(["inspect", "--format=json", self.name(intent)]))[0]
        labels = (value.get("Config") or {}).get("Labels") or {}
        if labels.get("lynewright.source.intent") != digest or labels.get("lynewright.source.build") != intent.build_id:
            raise RuntimeError("Build container ownership changed; operator inspection is required.")
        self.podman(["rm", "--force", self.name(intent)])

    def result(self, intent, digest, *, image_id=None, artifact=None, error="", diagnostic_excerpt="") -> dict:
        derivation_sha256 = hashlib.sha256(canonical_json(intent.source_derivation).encode()).hexdigest() if intent.source_derivation else None
        provenance = {"intent_sha256": digest, "artifact": artifact or {}, "image_id": image_id,
                      "toolchain": self.toolchain, "recipe_sha256": RECIPE_SHA256,
                      "source_derivation_sha256": derivation_sha256}
        return SourceBuildResult.model_validate({
            "build_id": intent.build_id, "intent_sha256": digest, "builder_image": intent.builder_image,
            "output_image_id": image_id, "source_archive_sha256": intent.source.archive_sha256,
            "source_derivation_sha256": derivation_sha256,
            "lockfile_sha256": intent.lockfile_sha256, "dependency_bundle_sha256": intent.dependencies.bundle_sha256,
            "recipe_sha256": intent.recipe_sha256, "target_platform": intent.target_platform,
            "completed_at": int(time.time()), "status": "failed" if error else "built", "error_code": error,
            "diagnostic_excerpt": diagnostic_excerpt[-12_000:],
            "provenance_sha256": hashlib.sha256(canonical_json(provenance).encode()).hexdigest() if image_id else None,
        }).model_dump(mode="json")

    def failure_resources(self, intent) -> dict:
        # Read before cleanup: cleanup's SIGKILL is not evidence of a build OOM.
        code = "import json; from pathlib import Path; r=Path('/sys/fs/cgroup'); print(json.dumps({n:(r/n).read_text()[:1024] for n in ('memory.events','memory.peak','memory.max') if (r/n).is_file()}))"
        try:
            value = json.loads(self.podman(["exec", self.name(intent), "python", "-I", "-c", code],
                                           timeout=5, max_output=4096))
            counters = {key: int(number) for line in value.get("memory.events", "").splitlines()
                        for key, number in [line.split()] if key in {"oom", "oom_kill", "max"}}
            return {"memory_events": counters,
                    "memory_peak_bytes": int(value["memory.peak"]) if value.get("memory.peak", "").strip().isdigit() else None,
                    "memory_limit_bytes": int(value["memory.max"]) if value.get("memory.max", "").strip().isdigit() else None}
        except Exception:
            return {"status": "unavailable"}

    def build(self, envelope: dict):
        intent = NodeMcpBuildIntent.model_validate(envelope["intent"])
        digest = hashlib.sha256(canonical_json(intent).encode()).hexdigest()
        if digest != envelope["intent_hash"] or intent.recipe_sha256 != RECIPE_SHA256 or intent.worker_id != self.worker_id:
            raise RuntimeError("Source build dispatch does not match the approved intent and recipe.")
        assert_source_build_worker_compatible(intent, self.capabilities(), now_epoch=int(time.time()))
        if intent.lockfile_path != "package-lock.json" or intent.egress_profile != "none" or intent.credential_refs:
            raise RuntimeError("Source recipe does not support custom lock paths, build credentials or network access.")
        if shutil.disk_usage(self.root).free < 1_000_000_000:
            raise RuntimeError("Source worker has insufficient free storage.")
        if self.db.execute("SELECT 1 FROM builds WHERE id=?", (intent.build_id,)).fetchone():
            raise RuntimeError("A recorded build must be reconciled, never replayed.")
        self.db.execute("INSERT INTO builds(id,intent_json,intent_hash,lease_id,phase) VALUES(?,?,?,?,'claimed')",
                        (intent.build_id, canonical_json(intent), digest, envelope["lease_id"]))
        self.db.commit()
        directory = self.root / intent.build_id
        directory.mkdir(mode=0o700)
        inputs = directory / "inputs"; inputs.mkdir(mode=0o755)
        recipe = directory / "recipe"; recipe.mkdir(mode=0o755)
        # The service has umask 0077; container UID 10001 needs read/traverse
        # access to these explicitly read-only mount roots.
        inputs.chmod(0o755); recipe.chmod(0o755)
        (recipe / "build.py").write_text(BUILD_SCRIPT)
        (recipe / "build.py").chmod(0o444)
        (inputs / "intent.json").write_text(canonical_json(intent)); (inputs / "intent.json").chmod(0o444)
        deadline = min(time.time() + intent.build_timeout_seconds, envelope["lease_until"])
        next_lease_check = 0

        def check():
            nonlocal next_lease_check
            if self.stopping or time.time() >= deadline:
                raise RuntimeError("Source build deadline exceeded.")
            if time.monotonic() >= next_lease_check:
                self.report_capabilities()
                self.request(f"/api/deployer/v1/source-builds/{intent.build_id}/lease", {"lease_id": envelope["lease_id"]})
                next_lease_check = time.monotonic() + 5

        result = None
        try:
            for kind, filename, size, sha in (
                ("source", "source.tar.gz", intent.source.archive_bytes, intent.source.archive_sha256),
                ("dependencies", "dependencies.zip", intent.dependencies.bundle_bytes, intent.dependencies.bundle_sha256)):
                path = inputs / filename
                self.download(f"/api/deployer/v1/source-builds/{intent.build_id}/artifacts/{kind}", path,
                              lease_id=envelope["lease_id"], expected_bytes=size, expected_sha256=sha, check=check)
                path.chmod(0o444)
            verified_inputs = verify_build_inputs(intent, inputs / "source.tar.gz", inputs / "dependencies.zip", check=check)
            assert_build_memory_compatible(intent, verified_inputs)
            self.podman(["create", "--pull=never", "--name=" + self.name(intent),
                "--label=lynewright.source.intent=" + digest, "--label=lynewright.source.build=" + intent.build_id,
                "--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges",
                "--log-driver=none", "--memory=" + str(intent.memory_bytes), "--cpus=" + str(intent.cpu_millis / 1000),
                *self.batch_flags(intent.memory_bytes),
                "--pids-limit=" + str(intent.pids), "--user=10001:10001",
                f"--tmpfs=/work:rw,nosuid,nodev,size={intent.build_disk_bytes},mode=1777",
                "--tmpfs=/tmp:rw,nosuid,nodev,size=16777216,mode=1777",
                "--volume=" + str(inputs) + ":/inputs:ro,Z", "--volume=" + str(recipe) + ":/recipe:ro,Z",
                "--entrypoint=python", intent.builder_image, "-I", "-c", "import time,sys;time.sleep(int(sys.argv[1]))",
                str(max(1, int(deadline - time.time())))])
            self.db.execute("UPDATE builds SET phase='executing' WHERE id=?", (intent.build_id,)); self.db.commit()
            self.podman(["start", self.name(intent)])
            self.podman(["exec", self.name(intent), "python", "-I", "/recipe/build.py"],
                        timeout=max(1, deadline - time.time()), check=check)
            export = directory / "export.tar"
            self.podman(["cp", self.name(intent) + ":/work/runtime.tar", "-"], output_path=export,
                        max_output=250_020_480, timeout=max(1, deadline - time.time()), check=check)
            artifact_path = directory / "runtime.tar"
            with tarfile.open(export, "r:") as archive:
                members = archive.getmembers()
                if len(members) != 1 or not members[0].isfile() or members[0].size > 250_000_000:
                    raise RuntimeError("Unexpected bounded runtime export envelope.")
                with archive.extractfile(members[0]) as source, artifact_path.open("xb") as output:
                    while chunk := source.read(1024 * 1024):
                        check(); output.write(chunk)
            artifact = inspect_runtime_artifact(artifact_path, entrypoint=intent.entrypoint, check=check)
            self.db.execute("UPDATE builds SET phase='packaging',artifact_json=? WHERE id=?", (canonical_json(artifact), intent.build_id)); self.db.commit()
            argv = ["node", "/app/" + intent.entrypoint, *intent.runtime_argv[2:]]
            containerfile = RUNTIME_CONTAINERFILE.replace("%RUNTIME_IMAGE%", intent.runtime_image).replace("%ARGV%", json.dumps(argv))
            (directory / "Containerfile").write_text(containerfile)
            self.podman(["build", "--pull=never", "--network=none", "--layers=false",
                "--label=lynewright.source.intent=" + digest, "--label=lynewright.source.artifact=" + artifact["sha256"],
                "--tag=localhost/lynewright-source:" + intent.build_id, "--file=" + str(directory / "Containerfile"), str(directory)],
                timeout=max(1, deadline - time.time()), check=check)
            image_id = self.image(intent, digest)
            result = self.result(intent, digest, image_id=image_id, artifact=artifact)
        except Exception as exc:
            diagnostic = {"error_type":type(exc).__name__,"message":str(exc)[:1000],
                          "bounded_output":exc.output_preview.decode('utf-8','replace') if isinstance(exc,SourceCommandError) else str(exc) if isinstance(exc,SourceInputError) else ""}
            if isinstance(exc, SourceCommandError):
                diagnostic["worker_command_returncode"] = exc.returncode
                diagnostic["resources_before_cleanup"] = self.failure_resources(intent)
            (directory / 'failure-log.txt').write_text(json.dumps(diagnostic))
            (directory / 'failure-log.txt').chmod(0o600)
            result = self.result(intent, digest, error="source_build_execution_failed",
                                 diagnostic_excerpt=canonical_json(diagnostic))
        finally:
            self.remove_owned_container(intent, digest)
            for relative in ("inputs/source.tar.gz", "inputs/dependencies.zip", "runtime.tar", "export.tar"):
                (directory / relative).unlink(missing_ok=True)
        self.db.execute("UPDATE builds SET phase=?,result_json=? WHERE id=?", (result["status"], canonical_json(result), intent.build_id)); self.db.commit()
        self.request(f"/api/deployer/v1/source-builds/{intent.build_id}/complete", {"lease_id": envelope["lease_id"], "result": result})
        self.db.execute("UPDATE builds SET phase=? WHERE id=?", ("reported_" + result["status"], intent.build_id)); self.db.commit()

    def reconcile(self):
        for row in self.db.execute("SELECT * FROM builds WHERE phase='releasing'").fetchall():
            try:self.release({'intent':json.loads(row['intent_json']),'intent_hash':row['intent_hash'],'lease_id':row['lease_id']})
            except urllib.error.HTTPError as exc:
                if exc.code not in {404,409,422}:raise
                self.db.execute("UPDATE builds SET phase='release_unacknowledged' WHERE id=?",(row['id'],));self.db.commit()
        for row in self.db.execute("SELECT * FROM builds WHERE phase IN ('claimed','executing','packaging')").fetchall():
            intent = NodeMcpBuildIntent.model_validate_json(row["intent_json"])
            self.remove_owned_container(intent, row["intent_hash"])
            result = self.result(intent, row["intent_hash"], error="worker_restarted_during_build")
            if row["phase"] == "packaging":
                try:
                    artifact = json.loads(row["artifact_json"])
                    image_id = self.image(intent, row["intent_hash"])
                    labels = json.loads(self.podman(["image", "inspect", "--format=json", image_id]))[0].get("Labels") or {}
                    if labels.get("lynewright.source.artifact") == artifact.get("sha256"):
                        result = self.result(intent, row["intent_hash"], image_id=image_id, artifact=artifact)
                except RuntimeError:
                    pass
            self.db.execute("UPDATE builds SET phase=?,result_json=? WHERE id=?", (result["status"], canonical_json(result), row["id"])); self.db.commit()
            for relative in ("inputs/source.tar.gz", "inputs/dependencies.zip", "runtime.tar", "export.tar"):
                (self.root / intent.build_id / relative).unlink(missing_ok=True)
        for row in self.db.execute("SELECT * FROM builds WHERE phase IN ('built','failed')").fetchall():
            if not self._report_due(row["id"]):
                continue
            try:
                self.request(f"/api/deployer/v1/source-builds/{row['id']}/complete", {"lease_id": row["lease_id"], "result": json.loads(row["result_json"])})
                self.db.execute("UPDATE builds SET phase=? WHERE id=?", ("reported_" + json.loads(row["result_json"])["status"], row["id"])); self.db.commit()
            except Exception:
                # A terminal/expired API result is never a reason to replay source code,
                # and a report the API keeps refusing is offered again ever more rarely
                # instead of on every pass.
                self._report_refused(row["id"])

    def _report_due(self, build_id):
        waiting = getattr(self, "_report_backoff", {}).get(build_id)
        return waiting is None or time.monotonic() >= waiting[0]

    def _report_refused(self, build_id):
        backoff = self.__dict__.setdefault("_report_backoff", {})
        first = float(os.environ.get("LYNEWRIGHT_SOURCE_REPORT_RETRY_SECONDS", "30"))
        ceiling = float(os.environ.get("LYNEWRIGHT_SOURCE_REPORT_RETRY_MAX_SECONDS", "3600"))
        delay = min(ceiling, backoff[build_id][1] * 2) if build_id in backoff else first
        backoff[build_id] = (time.monotonic() + delay, delay)

    def run(self):
        self.reconcile()
        claims = pacing.WaitingClaim(lambda path, payload, timeout: self.request(path, payload, timeout=timeout),
                                     "/api/deployer/v1/source-builds/claim", poll=pacing.poll_seconds, base_timeout=30)
        while not self.stopping:
            rest = pacing.poll_seconds()
            try:
                self.reconcile()
                # The claim is held by the API until there is work, but never past
                # the moment the next capability refresh is owed.
                envelope = claims.ask(limit=self.report_capabilities()).get("build")
                rest = claims.rest()
                if envelope:
                    try:
                        self.release(envelope) if envelope.get('action')=='release' else self.build(envelope)
                    except Exception:
                        intent = NodeMcpBuildIntent.model_validate(envelope["intent"])
                        digest = hashlib.sha256(canonical_json(intent).encode()).hexdigest()
                        if digest == envelope["intent_hash"] and intent.worker_id == self.worker_id and not self.db.execute("SELECT 1 FROM builds WHERE id=?", (intent.build_id,)).fetchone():
                            result = self.result(intent, digest, error="source_worker_precondition_failed")
                            self.db.execute("INSERT INTO builds(id,intent_json,intent_hash,lease_id,phase,result_json) VALUES(?,?,?,?,'failed',?)", (intent.build_id, canonical_json(intent), digest, envelope["lease_id"], canonical_json(result))); self.db.commit()
                        raise
            except Exception:
                rest = pacing.poll_seconds()
                print("Source worker paused after a control or policy error; recorded builds are not replayed.", flush=True)
            pacing.pause(rest, lambda: self.stopping)

    def release(self,envelope):
        intent=NodeMcpBuildIntent.model_validate(envelope['intent'])
        digest=hashlib.sha256(canonical_json(intent).encode()).hexdigest()
        if intent.worker_id!=self.worker_id or digest!=envelope['intent_hash']:
            raise RuntimeError('Source image release does not match this worker assignment.')
        row=self.db.execute('SELECT intent_hash FROM builds WHERE id=?',(intent.build_id,)).fetchone()
        if row and row['intent_hash']!=digest:raise RuntimeError('Source image release conflicts with its journal.')
        self._invalidate_slot_image_cache(intent.build_id)
        self.db.execute("INSERT INTO builds(id,intent_json,intent_hash,lease_id,phase) VALUES(?,?,?,?,'releasing') ON CONFLICT(id) DO UPDATE SET lease_id=excluded.lease_id,phase='releasing'",(intent.build_id,canonical_json(intent),digest,envelope['lease_id']));self.db.commit()
        name='localhost/lynewright-source:'+intent.build_id
        try:self.podman(['image','exists',name])
        except SourceCommandError as exc:
            if exc.returncode!=1:raise
        else:
            image_id=self.image(intent,digest)
            # No force/prune: Podman refuses if any container still references it.
            self.podman(['image','rm','--no-prune',image_id],timeout=60)
        self.request(f'/api/deployer/v1/source-builds/{intent.build_id}/release-complete',{'lease_id':envelope['lease_id']})
        self.db.execute("UPDATE builds SET phase='released' WHERE id=?",(intent.build_id,));self.db.commit()


def main():
    worker = SourceWorker()
    def stop(*_): worker.stopping = True
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    worker.run()


if __name__ == "__main__":
    main()
