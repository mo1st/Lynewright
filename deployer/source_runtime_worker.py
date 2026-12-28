"""Private MCP hosting and finite relay; never exposes host ports or a shell API."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import sqlite3
import time
import urllib.error

from execution_contracts import canonical_json
from execution_contracts.source_runtime import SourceRuntimeIntent, SourceRuntimeWorkerCapabilities
from execution_contracts.mcp_service import HTTP_RELAY, STDIO_BRIDGE, TRANSPORT_RECIPE_SHA256
from execution_contracts.network_recipe import BROKER_RECIPE_SHA256
from .source_control import COMMAND_UNAVAILABLE, SourceControl, SourceCommandError
from .host_resources import host_ceilings
from . import pacing


class RecoveryError(RuntimeError):
    def __init__(self, code, detail, *, terminal=False):
        super().__init__(detail)
        self.code = code
        self.terminal = terminal


class SourceRuntimeWorker(SourceControl):
    recovery_max_attempts = 3

    def __init__(self):
        super().__init__()
        if platform.system() != "Linux" or os.geteuid() == 0:
            raise RuntimeError("Private runtime worker requires a non-root Linux account.")
        self.worker_id = os.environ.get("LYNEWRIGHT_SOURCE_WORKER_ID", "")
        if not re.fullmatch(r"dw_[a-f0-9]{32}", self.worker_id):
            raise RuntimeError("Enrolled worker identity is required.")
        self.root = Path(os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_DATA_DIR", ""))
        if not self.root.is_absolute() or any(c in str(self.root) for c in (':',',','"','\n','\r')):
            raise RuntimeError("A private absolute runtime data directory is required.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise RuntimeError("Runtime data directory must be private and owned by this account.")
        import fcntl
        fd = os.open(self.root / "worker.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "a+b")
        if os.fstat(fd).st_nlink != 1:
            raise RuntimeError("Runtime worker lock must be private.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = sqlite3.connect(self.root / "runtimes.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL"); self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("CREATE TABLE IF NOT EXISTS runtimes(id TEXT PRIMARY KEY,intent_json TEXT NOT NULL,intent_hash TEXT NOT NULL,lease_id TEXT NOT NULL,phase TEXT NOT NULL)")
        runtime_columns = {column[1] for column in self.db.execute("PRAGMA table_info(runtimes)")}
        for name, declaration in (("recovery_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                  ("recovery_next", "REAL NOT NULL DEFAULT 0"),
                                  ("recovery_held", "INTEGER NOT NULL DEFAULT 0"),
                                  ("recovery_error", "TEXT NOT NULL DEFAULT ''")):
            if name not in runtime_columns:
                self.db.execute(f"ALTER TABLE runtimes ADD COLUMN {name} {declaration}")
        self.db.commit()
        info = json.loads(self.podman(["info", "--format=json"]))
        if not info.get("host", {}).get("security", {}).get("rootless") or info.get("host", {}).get("cgroupVersion") != "v2":
            raise RuntimeError("Private runtimes require rootless Podman and cgroup v2.")
        # Reuse the same empirical cgroup/quota/toolchain gate as the builder.
        from .source_worker import SourceWorker
        self.builder = os.environ.get("LYNEWRIGHT_SOURCE_BUILDER_IMAGE", "")
        self.runtime = os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_IMAGE", self.builder)
        self.toolchain = SourceWorker.probe_toolchain(self)
        self.verify_batch_flags(self.builder)
        self.target = self.toolchain["target_platform"]
        self.total_memory = int(os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_TOTAL_MEMORY_BYTES", "1073741824"))
        self.max_runtimes = int(os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_MAX_RUNTIMES", "4"))
        if not 1 <= self.max_runtimes <= 16:
            raise RuntimeError("LYNEWRIGHT_SOURCE_RUNTIME_MAX_RUNTIMES must be between 1 and 16.")
        self.broker_enabled = os.environ.get("LYNEWRIGHT_SOURCE_BROKER_ENABLED") == "1"
        if self.broker_enabled and len(str(self.root).encode()) + 60 > 100:
            raise RuntimeError("Use a shorter private runtime directory for the Unix broker socket.")
        self.last_authorized = 0
        self.next_lease_check = {}
        self.active_envelopes = {}
        from .source_companions import CompanionHosting
        self.companions = CompanionHosting(self)
        self.capabilities()

    def podman(self, args, **kwargs):
        return self.command(["podman", *args], **kwargs)

    def capabilities(self):
        rows = self.db.execute("SELECT intent_json,phase FROM runtimes WHERE recovery_held=1 AND phase IN ('running','needs_attention')").fetchall()
        retained = len(rows)
        reserved = sum(SourceRuntimeIntent.model_validate_json(row[0]).reserved_memory_bytes for row in rows)
        held = sum(row["phase"] == "needs_attention" for row in rows)
        # The env values are the operator's starting defaults. The advertised
        # max_* values are host-derived ceilings this worker enforces; Lynewright
        # resource settings pick effective limits between the two.
        default_runtimes = getattr(self, "max_runtimes", 4)
        default_memory = min(self.total_memory, 1_073_741_824)
        ceilings = host_ceilings(disk_path=getattr(self, "root", None), floor_container_memory=default_memory,
            floor_total_memory=self.total_memory, floor_cpu_millis=2000,
            floor_image_bytes=1_073_741_824, floor_build_disk=0)
        return SourceRuntimeWorkerCapabilities(worker_id=self.worker_id, observed_at=int(time.time()),
            private_mcp_enabled=True, rootless_podman=True, cgroup_v2=True, network_isolated=True,
            platforms=[self.target], transports=["mcp_http", "mcp_stdio"], transport_recipe_sha256=TRANSPORT_RECIPE_SHA256,
            max_runtimes=16, retained_runtimes=retained, reserved_memory_bytes=reserved,
            held_by_needs_attention=held, max_total_memory_bytes=ceilings.total_memory_bytes,
            max_memory_bytes=ceilings.container_memory_bytes, max_cpu_millis=ceilings.cpu_millis, max_pids=256,
            default_runtimes=default_runtimes, default_total_memory_bytes=self.total_memory,
            default_memory_bytes=default_memory, default_cpu_millis=2000,
            max_companion_image_bytes=ceilings.companion_image_bytes, default_companion_image_bytes=1_073_741_824,
            host_memory_bytes=ceilings.host_memory_bytes, host_reserved_memory_bytes=ceilings.reserved_memory_bytes,
            host_cpu_millis=ceilings.host_cpu_millis,
            brokered_http=self.broker_enabled, companion_services=self.broker_enabled,
            broker_recipe_sha256=BROKER_RECIPE_SHA256 if self.broker_enabled else "")

    def validate_intent(self, intent, digest, approved_hash):
        caps = self.capabilities()
        build = intent.build_intent
        if (digest != approved_hash or build.worker_id != self.worker_id or build.target_platform != self.target
                or intent.build_intent_sha256 != hashlib.sha256(canonical_json(build).encode()).hexdigest()
                or intent.transport_recipe_sha256 != TRANSPORT_RECIPE_SHA256 or intent.memory_bytes > caps.max_memory_bytes
                or intent.cpu_millis > caps.max_cpu_millis or intent.pids > caps.max_pids
                or any(c.memory_bytes > caps.max_memory_bytes or c.cpu_millis > caps.max_cpu_millis
                       or c.max_image_bytes > (caps.max_companion_image_bytes or 1_073_741_824) for c in getattr(intent, "companions", ()))
                or build.egress_profile != "none" or build.credential_refs):
            raise RecoveryError("runtime_contract_invalid", "The approved runtime no longer fits this worker's fixed isolated hosting contract.")
        if intent.egress_profile == "brokered_http" and (not self.broker_enabled or intent.broker_recipe_sha256 != BROKER_RECIPE_SHA256):
            raise RecoveryError("broker_policy_unavailable", "The approved broker recipe is not enabled on this worker.")
        return caps

    def check_runtime_lease(self, intent, *, force=False):
        if force or time.monotonic() >= self.next_lease_check.get(intent.runtime_id,0):
            envelope = self.active_envelopes[intent.runtime_id]
            status = self.request(f"/api/deployer/v1/source-runtimes/{intent.runtime_id}/recovery-lease", {"lease_id":envelope["lease_id"]})
            if not status.get("active"):
                raise RecoveryError(status.get("reason") or "lease_inactive", "The API did not confirm an active runtime lease.", terminal=status.get("terminal", False))
            if status.get("intent_hash") != envelope.get("intent_hash") or status.get("image_id") != intent.image_id:
                raise RecoveryError("approved_intent_changed", "The API lease no longer matches the approved intent and image.")
            self.last_authorized = time.monotonic()
            self.next_lease_check[intent.runtime_id] = time.monotonic()+5
            return status

    @staticmethod
    def name(intent): return "lw-source-" + intent.runtime_id

    def inspect(self, intent, digest):
        try:
            self.podman(["container", "exists", self.name(intent)])
        except SourceCommandError as exc:
            if exc.returncode == 1: return None
            raise
        data = json.loads(self.podman(["inspect", "--format=json", self.name(intent)]))[0]
        labels = data.get("Config", {}).get("Labels") or {}
        if labels.get("lynewright.source.runtime") != intent.runtime_id or labels.get("lynewright.source.intent") != digest or str(data.get("Image") or '').removeprefix('sha256:') != intent.image_id.removeprefix('sha256:'):
            raise RecoveryError("container_identity_mismatch", "Container labels or image id differ from the approved journal.")
        return data

    def observe(self, row, state, *, error_code="", error_detail="", capacity_held=None):
        intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
        self.request(f"/api/deployer/v1/source-runtimes/{intent.runtime_id}/observe", {
            "lease_id": row["lease_id"], "state": state, "image_id": intent.image_id,
            "error_code": error_code, "error_detail": error_detail,
            "capacity_held": state == "running" if capacity_held is None else capacity_held})

    @staticmethod
    def failure_code(error):
        if getattr(error, "code", None):
            return error.code
        if isinstance(error, SourceCommandError):
            return "runtime_command_failed"
        if isinstance(error, ValueError) and "OCI expanded layer set" in str(error):
            return "companion_image_expanded_budget_exceeded"
        if isinstance(error, ValueError) and "OCI compressed layer set" in str(error):
            return "companion_image_compressed_budget_exceeded"
        return "runtime_requires_attention"

    def failure_detail(self, intent, digest, detail=""):
        values = [str(detail or "")]
        data = self.inspect(intent, digest)
        if data and not data.get("State", {}).get("Running"):
            try:
                output = self.podman(["logs", "--tail=20", self.name(intent)])
                values.append(output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output or ""))
            except Exception:
                pass
        secrets = [getattr(self, "token", "")]
        for service in getattr(intent, "companions", []):
            for index, _configuration in enumerate(service.files):
                path = self.root / intent.runtime_id / ("config-" + service.name) / str(index)
                try:
                    if not path.is_symlink() and path.is_file() and path.stat().st_nlink == 1:
                        content = path.read_text(encoding="utf-8")[:32768]
                        secrets.extend(re.findall(r"(?i)\b[a-f0-9]{64}\b", content))
                except OSError:
                    pass
        result = "\n".join(values)
        for secret in sorted((value for value in secrets if value), key=len, reverse=True):
            result = result.replace(secret, "[redacted]")
        result = re.sub(r"(?i)\b[a-f0-9]{64}\b", "[redacted]", result)
        return result[-1200:]

    def _attention(self, row, intent, error, *, held=False, retry_at=0, attempts=None):
        code = self.failure_code(error)
        detail = str(error) if getattr(error, "code", None) else "Runtime recovery could not be verified."
        self.db.execute("UPDATE runtimes SET phase='needs_attention',recovery_held=?,recovery_error=?,recovery_next=?,recovery_attempts=COALESCE(?,recovery_attempts) WHERE id=?",
                        (int(held), code, retry_at, attempts, intent.runtime_id))
        self.db.commit()
        self.observe(row, "needs_attention", error_code=code, error_detail=detail, capacity_held=held)

    def _unchecked(self):
        return self.__dict__.setdefault("_unchecked_runtimes", {})

    def check_unavailable(self, row, intent, error):
        """Podman could not answer: phase, container and relay stay as they are.

        The next sync checks again. Checks that keep failing for the configured
        count or time are reported once as recoverable attention (the lease stays
        active); the next good check reports running again.
        """
        now = time.monotonic()
        first, failures, reported = self._unchecked().get(intent.runtime_id, (now, 0, False))
        failures += 1
        print(f"Private runtime {intent.runtime_id}: container check could not run ({error}); "
              f"left unchanged, checking again next sync (failure {failures}).", flush=True)
        limit_failures, limit_seconds = pacing.check_attention_failures(), pacing.check_attention_seconds()
        if not reported and ((limit_failures and failures >= limit_failures) or (limit_seconds and now - first >= limit_seconds)):
            self.observe(row, "needs_attention", error_code="runtime_requires_attention",
                         error_detail="Podman has not answered the container checks; nothing was changed.",
                         capacity_held=bool(row["recovery_held"]))
            reported = True
        self._unchecked()[intent.runtime_id] = (first, failures, reported)

    def _remove_owned(self, intent, digest):
        data = self.inspect(intent, digest)
        if data:
            container_id = data.get("Id")
            if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                raise RecoveryError("container_identity_mismatch", "The approved container id is invalid.")
            self.podman(["rm", "--force", "--volumes", container_id])
        if intent.egress_profile == "brokered_http":
            self.companions.stop(intent, digest)

    def report_capabilities(self):
        """Post capabilities when capacity changed or the refresh interval passed."""
        report = self.capabilities().model_dump(mode="json")
        gate = self.__dict__.setdefault("_capabilities_sent", pacing.Refresh())
        # Free disk moves constantly; it is delivered by the refresh, not treated as a change.
        value = pacing.fingerprint(report, ignore=("observed_at", "max_companion_image_bytes"))
        if gate.due(value, pacing.runtime_capabilities_refresh_seconds()):
            self.request("/api/deployer/v1/source-runtime-capabilities", report)
            gate.sent(value)

    def _steady(self):
        return self.__dict__.setdefault("_steady_runtimes", {})

    def steady(self, envelope):
        """True while a runtime this worker just verified as running needs no new look.

        Only an unchanged ``observe`` assignment qualifies; a start, a stop, a
        different lease or intent, or any local state other than running is
        handled at once.
        """
        runtime_id = envelope["intent"]["runtime_id"]
        verified = self._steady().get(runtime_id)
        if (envelope.get("action") != "observe" or verified is None
                or verified[1:] != (envelope.get("intent_hash"), envelope.get("lease_id"))
                or time.monotonic() - verified[0] >= pacing.steady_check_seconds()):
            return False
        return self.db.execute("SELECT 1 FROM runtimes WHERE id=? AND phase='running' AND intent_hash=? AND lease_id=?",
                               (runtime_id, envelope.get("intent_hash"), envelope.get("lease_id"))).fetchone() is not None

    def recover_existing(self, row, envelope):
        intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
        self._steady().pop(intent.runtime_id, None)
        self.active_envelopes[intent.runtime_id] = envelope
        encoded = canonical_json(intent)
        digest = hashlib.sha256(encoded.encode()).hexdigest()
        if digest != row["intent_hash"] or digest != envelope.get("intent_hash") or row["lease_id"] != envelope.get("lease_id"):
            self._attention(row, intent, RecoveryError("approved_intent_changed", "The durable journal and API approval do not match."))
            return
        try:
            lease = self.request(f"/api/deployer/v1/source-runtimes/{intent.runtime_id}/recovery-lease", {"lease_id": row["lease_id"]})
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                lease = {"active": False, "terminal": True, "reason": "runtime_removed"}
            else:
                raise
        if not lease.get("active"):
            if lease.get("terminal"):
                try:
                    self._remove_owned(intent, digest)
                except COMMAND_UNAVAILABLE as exc:
                    self.check_unavailable(row, intent, exc)
                    return
                except RecoveryError as exc:
                    self._attention(row, intent, exc)
                    return
                self.db.execute("UPDATE runtimes SET phase='stopped',recovery_held=0,recovery_error='',recovery_next=0 WHERE id=?", (intent.runtime_id,))
                self.db.commit()
                if lease.get("reason") == "stop_requested":
                    self.observe(row, "stopped", capacity_held=False)
                return
            try:
                data = self.inspect(intent, digest)
                held = bool(data and data.get("State", {}).get("Running"))
            except RecoveryError:
                held = False
            self._attention(row, intent, RecoveryError(lease.get("reason") or "lease_inactive", "The API lease is not valid for recovery."), held=held)
            return
        if lease.get("intent_hash") != digest or lease.get("image_id") != intent.image_id:
            self._attention(row, intent, RecoveryError("approved_intent_changed", "The API lease no longer matches the approved intent and image."))
            return
        try:
            data = self.inspect(intent, digest)
        except COMMAND_UNAVAILABLE as exc:
            self.check_unavailable(row, intent, exc)
            return
        except RecoveryError as exc:
            self._attention(row, intent, exc)
            return
        self._unchecked().pop(intent.runtime_id, None)
        if data is None:
            self._attention(row, intent, RecoveryError("container_missing", "The journaled container is missing; it was not recreated."))
            return
        container_id = data.get("Id")
        if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
            self._attention(row, intent, RecoveryError("container_identity_mismatch", "The approved container id is invalid."))
            return
        state = data.get("State", {}).get("Status")
        held = state == "running"
        try:
            self.validate_intent(intent, digest, envelope.get("intent_hash"))
        except RecoveryError as exc:
            self._attention(row, intent, exc, held=held)
            return
        if state == "paused":
            self._attention(row, intent, RecoveryError("runtime_paused", "The approved runtime is paused and was not restarted."), held=True)
            return
        attempts = row["recovery_attempts"]
        restarted = state != "running"
        try:
            companion_unhealthy = intent.egress_profile == "brokered_http" and not self.companions.healthy(intent, digest)
        except COMMAND_UNAVAILABLE as exc:
            self.check_unavailable(row, intent, exc)
            return
        except Exception:
            self._attention(row, intent, RecoveryError("broker_companion_identity_mismatch", "A companion assignment no longer matches its approved identity."), held=held)
            return
        try:
            needs_start = state != "running" or companion_unhealthy
            retry_at = row["recovery_next"]
            if needs_start:
                if attempts >= self.recovery_max_attempts and row["phase"] == "needs_attention":
                    return
                now = time.time()
                if attempts >= self.recovery_max_attempts:
                    self._attention(row, intent, RecoveryError("recovery_attempts_exhausted", "The bounded runtime restart attempts were exhausted."), held=held, attempts=attempts)
                    return
                if now < retry_at:
                    if row["phase"] != "needs_attention" or not row["recovery_held"]:
                        self._attention(row, intent, RecoveryError("runtime_start_failed", "The approved runtime restart is waiting for its bounded retry delay."),
                                        held=True, retry_at=retry_at, attempts=attempts)
                    return
                caps = self.capabilities()
                other_rows = self.db.execute("SELECT intent_json FROM runtimes WHERE id<>? AND (phase='running' OR (phase='needs_attention' AND recovery_held=1))",
                                             (intent.runtime_id,)).fetchall()
                if (len(other_rows) >= caps.max_runtimes or
                        sum(SourceRuntimeIntent.model_validate_json(item[0]).reserved_memory_bytes for item in other_rows) + intent.reserved_memory_bytes > caps.max_total_memory_bytes):
                    self._attention(row, intent, RecoveryError("worker_capacity_exhausted", "The existing runtime cannot be restarted within the worker's current capacity."), held=False)
                    return
                attempts += 1
                retry_at = now + (2 ** attempts)
                self.db.execute("UPDATE runtimes SET recovery_attempts=?,recovery_next=? WHERE id=?", (attempts, retry_at, intent.runtime_id))
                self.db.commit()
                self.check_runtime_lease(intent, force=True)
            if intent.egress_profile == "brokered_http":
                self.companions.recover(intent, digest)
                if not self.companions.healthy(intent, digest):
                    raise RecoveryError("broker_companion_unhealthy", "A required broker companion is not running and healthy.")
                self.companions.start_broker(intent, digest)
            if restarted:
                self._attention(row, intent, RecoveryError("runtime_start_failed", "The approved runtime is being restarted from its existing container."),
                                held=True, retry_at=retry_at, attempts=attempts)
                self.check_runtime_lease(intent, force=True)
                data = self.inspect(intent, digest)
                if not data or data.get("Id") != container_id:
                    raise RecoveryError("container_identity_mismatch", "The approved container identity changed before restart.")
                if data.get("State", {}).get("Status") != "running":
                    self.podman(["start", container_id])
                data = self.inspect(intent, digest)
                if not data or data.get("State", {}).get("Status") != "running":
                    raise RecoveryError("runtime_start_failed", "The existing approved runtime container did not enter running state.")
            held = True
            if intent.egress_profile == "brokered_http" and restarted:
                self.companions.source_proxy(intent)
                if not self.companions.healthy(intent, digest):
                    raise RecoveryError("broker_companion_unhealthy", "A required broker companion is not running and healthy.")
        except RecoveryError as exc:
            if exc.terminal:
                try:
                    self._remove_owned(intent, digest)
                    self.db.execute("UPDATE runtimes SET phase='stopped',recovery_held=0,recovery_error='',recovery_next=0 WHERE id=?", (intent.runtime_id,))
                    self.db.commit()
                    if exc.code == "stop_requested":
                        self.observe(row, "stopped", capacity_held=False)
                except COMMAND_UNAVAILABLE as error:
                    self.check_unavailable(row, intent, error)
                except Exception:
                    self._attention(row, intent, RecoveryError("container_identity_mismatch", "A terminal runtime container could not be safely removed."))
                return
            final = attempts >= self.recovery_max_attempts and exc.code not in {"container_identity_mismatch", "broker_companion_unhealthy"}
            error = RecoveryError("recovery_attempts_exhausted", "The bounded runtime restart attempts were exhausted.") if final else exc
            self._attention(row, intent, error, held=held, retry_at=0 if final else retry_at, attempts=attempts)
            return
        except Exception as exc:
            code = getattr(exc, "code", "runtime_start_failed")
            retryable = code in {"runtime_start_failed", "broker_companion_start_failed"}
            final = retryable and attempts >= self.recovery_max_attempts
            error = (RecoveryError("recovery_attempts_exhausted", "The bounded runtime restart attempts were exhausted.") if final
                     else RecoveryError(code, str(exc) if getattr(exc, "code", None) else "Podman could not recover the existing approved runtime resources."))
            self._attention(row, intent, error, held=held or (retryable and not final), retry_at=0 if final or not retryable else retry_at, attempts=attempts)
            return
        self.db.execute("UPDATE runtimes SET phase='running',recovery_held=1,recovery_attempts=0,recovery_next=0,recovery_error='' WHERE id=?", (intent.runtime_id,))
        self.db.commit()
        self.observe(row, "running", capacity_held=True)
        # Lease, container identity and state were all just verified and reported.
        self._steady()[intent.runtime_id] = (time.monotonic(), digest, row["lease_id"])

    def apply(self, envelope):
        intent = SourceRuntimeIntent.model_validate(envelope["intent"])
        self._steady().pop(intent.runtime_id, None)
        encoded = canonical_json(intent); digest = hashlib.sha256(encoded.encode()).hexdigest()
        caps = self.validate_intent(intent, digest, envelope.get("intent_hash"))
        build = intent.build_intent
        self.active_envelopes[intent.runtime_id] = envelope
        row = self.db.execute("SELECT * FROM runtimes WHERE id=?", (intent.runtime_id,)).fetchone()
        if row and (row["intent_hash"] != digest or row["lease_id"] != envelope["lease_id"]):
            raise RecoveryError("approved_intent_changed", "Private runtime identity conflicts with its durable journal.")
        if row and envelope["action"] != "stop":
            self.recover_existing(row, envelope)
            return
        if envelope["action"] == "stop" and row is None:
            data = self.inspect(intent, digest)
            if data:
                container_id = data.get("Id")
                if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                    raise RecoveryError("container_identity_mismatch", "The approved container id is invalid.")
                self.podman(["rm", "--force", "--volumes", container_id])
            self.db.execute("INSERT INTO runtimes(id,intent_json,intent_hash,lease_id,phase,recovery_held) VALUES(?,?,?,?, 'stopped',0)",
                            (intent.runtime_id, encoded, digest, envelope["lease_id"]))
            self.db.commit()
            self.observe({"intent_json": encoded, "lease_id": envelope["lease_id"]}, "stopped")
            return
        if envelope["action"] == "start" and row is None:
            retained = self.db.execute("SELECT intent_json FROM runtimes WHERE recovery_held=1 AND phase IN ('running','needs_attention')").fetchall()
            if len(retained) >= caps.max_runtimes or sum(SourceRuntimeIntent.model_validate_json(r[0]).reserved_memory_bytes for r in retained) + intent.reserved_memory_bytes > caps.max_total_memory_bytes:
                raise RuntimeError("Local private runtime capacity is exhausted.")
            image = json.loads(self.podman(["image", "inspect", "--format=json", intent.image_id]))[0]
            labels = image.get("Labels") or {}
            if str(image.get("Id") or '').removeprefix('sha256:') != intent.image_id.removeprefix('sha256:') or labels.get("lynewright.source.intent") != intent.build_intent_sha256:
                raise RuntimeError("Runtime image does not belong to the approved build.")
            self.db.execute("INSERT INTO runtimes(id,intent_json,intent_hash,lease_id,phase,recovery_held) VALUES(?,?,?,?, 'creating',1)",
                            (intent.runtime_id, encoded, digest, envelope["lease_id"])); self.db.commit()
            self.check_runtime_lease(intent, force=True)
            if intent.egress_profile == 'brokered_http':
                self.companions.provision(intent,digest)
                self.companions.start_broker(intent,digest)
            args = ["create", "--pull=never", "--name=" + self.name(intent), "--network=none", "--read-only", "--image-volume=ignore",
                "--cap-drop=ALL", "--security-opt=no-new-privileges", "--log-driver=k8s-file", "--log-opt=max-size=1048576", "--user=10001:10001",
                "--label=lynewright.source.runtime=" + intent.runtime_id, "--label=lynewright.source.intent=" + digest,
                "--memory=" + str(intent.memory_bytes), "--cpus=" + str(intent.cpu_millis / 1000), "--pids-limit=" + str(intent.pids),
                *self.batch_flags(intent.memory_bytes),
                f"--tmpfs=/tmp:rw,nosuid,nodev,size={intent.tmp_bytes},mode=1777", "--env=HOME=/tmp", "--env=TMPDIR=/tmp"]
            for key, value in intent.environment.items(): args.append("--env=" + key + "=" + value)
            if intent.egress_profile == 'brokered_http':
                args += ['--volume=' + self.companions.mount(intent), '--env=HTTP_PROXY=http://127.0.0.1:18080',
                    '--env=HTTPS_PROXY=http://127.0.0.1:18080','--env=http_proxy=http://127.0.0.1:18080',
                    '--env=https_proxy=http://127.0.0.1:18080','--env=NO_PROXY=127.0.0.1,localhost','--env=NODE_USE_ENV_PROXY=1']
            if build.transport == "mcp_stdio":
                config = json.dumps({"argv": ["node", "/app/" + build.entrypoint, *build.runtime_argv[2:]], "port": build.service_port, "path": build.mcp_path})
                args += ["--env=LYNEWRIGHT_SOURCE_STDIO_CONFIG=" + config, "--entrypoint=node", intent.image_id, "-e", STDIO_BRIDGE]
            else:
                args += [intent.image_id]
            self.check_runtime_lease(intent, force=True)
            self.podman(args)
            self.check_runtime_lease(intent, force=True)
            self.podman(["start", self.name(intent)])
            if intent.egress_profile == 'brokered_http': self.companions.source_proxy(intent)
        row = self.db.execute("SELECT * FROM runtimes WHERE id=?", (intent.runtime_id,)).fetchone()
        if row is None:
            # API knows a start was dispatched, but this worker has no durable record.
            self.observe({"intent_json": encoded, "lease_id": envelope["lease_id"]}, "needs_attention"); return
        data = self.inspect(intent, digest)
        if envelope["action"] == "stop":
            if data:
                container_id = data.get("Id")
                if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                    raise RecoveryError("container_identity_mismatch", "The approved container id is invalid.")
                self.podman(["rm", "--force", container_id])
            if intent.egress_profile == 'brokered_http': self.companions.stop(intent,digest)
            state = "stopped"
        else:
            state = "running" if data and data.get("State", {}).get("Running") else "needs_attention"
            if state == 'running' and intent.egress_profile == 'brokered_http':
                if not self.companions.healthy(intent,digest): state = 'needs_attention'
                else: self.companions.start_broker(intent,digest)
        held = state == "running" or (state == "needs_attention" and bool(data and data.get("State", {}).get("Running")))
        self.db.execute("UPDATE runtimes SET phase=?,recovery_held=? WHERE id=?", (state, int(held), intent.runtime_id)); self.db.commit()
        self.observe(row, state, capacity_held=held,
                     error_code="broker_companion_unhealthy" if state == "needs_attention" and intent.egress_profile == "brokered_http" else "",
                     error_detail="A required broker companion is not running and healthy." if state == "needs_attention" and intent.egress_profile == "brokered_http" else "")

    def relay(self, request):
        row = self.db.execute("SELECT * FROM runtimes WHERE id=? AND phase='running'", (request["runtime_id"],)).fetchone()
        if row is None: raise RuntimeError("Private runtime is not locally running.")
        intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
        data = self.inspect(intent, row["intent_hash"])
        if not data or not data.get("State", {}).get("Running"): raise RuntimeError("Private runtime is unavailable.")
        encoded = json.dumps({"port": intent.build_intent.service_port, "path": intent.build_intent.mcp_path,
                              "payload": request["payload"], "headers": request["headers"],
                              "close_session": request["payload"].get("method") == "notifications/lynewright/session_end"}, separators=(",", ":"), ensure_ascii=True).encode()
        response = json.loads(self.podman(["exec", "-i", self.name(intent), "node", "-e", HTTP_RELAY],
                                         input_bytes=encoded, timeout=17, max_output=2_800_000))
        self.request(f"/api/deployer/v1/source-mcp/{request['id']}/complete", {"lease_id": request["lease_id"], "response": response})

    def shutdown_owned(self):
        for row in self.db.execute("SELECT * FROM runtimes WHERE phase<>'stopped'").fetchall():
            try:
                intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
                data = self.inspect(intent, row["intent_hash"])
                if data:
                    container_id = data.get("Id")
                    if not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                        raise RecoveryError("container_identity_mismatch", "The approved container id is invalid.")
                    self.podman(["rm", "--force", container_id])
                if intent.egress_profile == 'brokered_http': self.companions.stop(intent,row['intent_hash'])
                self.db.execute("UPDATE runtimes SET phase='stopped' WHERE id=?", (row["id"],)); self.db.commit()
            except Exception: pass

    def run(self):
        last_sync = None
        relay = pacing.WaitingClaim(lambda path, payload, timeout: self.request(path, payload, timeout=timeout),
                                    "/api/deployer/v1/source-mcp/claim", poll=pacing.relay_poll_seconds, base_timeout=30)
        while not self.stopping:
            rest = pacing.relay_poll_seconds()
            try:
                if last_sync is None or time.monotonic() - last_sync >= pacing.runtime_sync_seconds():
                    envelopes = self.request("/api/deployer/v1/source-runtimes/claim").get("runtimes", [])
                    self.last_authorized = time.monotonic()
                    claimed = set()
                    for envelope in envelopes:
                        runtime_id = envelope["intent"]["runtime_id"]
                        claimed.add(runtime_id)
                        if self.steady(envelope):
                            continue
                        try: self.apply(envelope)
                        except urllib.error.HTTPError as exc:
                            if exc.code in {401,403}: raise
                            error = RecoveryError("runtime_requires_attention", "The worker could not verify the approved runtime state.")
                            row = self.db.execute("SELECT * FROM runtimes WHERE id=?", (runtime_id,)).fetchone()
                            if row:
                                self._attention(row, SourceRuntimeIntent.model_validate(envelope["intent"]), error)
                            elif envelope.get("action") != "stop":
                                self.observe({'intent_json':canonical_json(envelope['intent']), 'lease_id':envelope['lease_id']},'needs_attention',error_code=error.code,error_detail=str(error),capacity_held=False)
                        except Exception as caught:
                            error = RecoveryError("runtime_requires_attention", "The worker could not verify the approved runtime state.")
                            row = self.db.execute("SELECT * FROM runtimes WHERE id=?", (runtime_id,)).fetchone()
                            if row:
                                if isinstance(caught, RecoveryError) and caught.terminal:
                                    self.recover_existing(row, envelope)
                                else:
                                    self._attention(row, SourceRuntimeIntent.model_validate(envelope["intent"]), caught if isinstance(caught, RecoveryError) else error)
                            elif envelope.get("action") != "stop":
                                self.observe({'intent_json':canonical_json(envelope['intent']), 'lease_id':envelope['lease_id']},'needs_attention',error_code=error.code,error_detail=str(error),capacity_held=False)
                    for row in self.db.execute("SELECT * FROM runtimes WHERE phase<>'stopped'").fetchall():
                        if row["id"] not in claimed:
                            intent = SourceRuntimeIntent.model_validate_json(row["intent_json"])
                            self.recover_existing(row, {"intent": json.loads(row["intent_json"]),
                                "intent_hash": row["intent_hash"], "lease_id": row["lease_id"], "action": "observe"})
                    self.report_capabilities()
                    last_sync = time.monotonic()
                # The API holds this claim until a request arrives, so a request is
                # relayed at once; the wait never runs past the next runtime sync.
                request = relay.ask(limit=last_sync + pacing.runtime_sync_seconds() - time.monotonic()).get("request")
                rest = relay.rest()
                if request:
                    try: self.relay(request)
                    except Exception:
                        self.request(f"/api/deployer/v1/source-mcp/{request['id']}/complete", {"lease_id": request["lease_id"],
                            "response": {"status_code": 502, "headers": {}, "body_base64": ""}})
                    rest = 0  # More requests may already be queued behind this one.
            except urllib.error.HTTPError as exc:
                if exc.code in {401, 403}:
                    self.shutdown_owned(); raise RuntimeError("Worker was revoked; owned private runtimes stopped.") from exc
                rest = pacing.relay_poll_seconds()
                self._steady().clear()  # After a control error every runtime is verified again.
                time.sleep(3)
            except Exception:
                rest = pacing.relay_poll_seconds()
                self._steady().clear()
                print("Private runtime reconciliation requires attention; no source process was replayed.", flush=True)
            pacing.pause(rest, lambda: self.stopping)


def main():
    worker = SourceRuntimeWorker()
    def stop(*_): worker.stopping = True
    signal.signal(signal.SIGTERM, stop); signal.signal(signal.SIGINT, stop)
    worker.run()


if __name__ == "__main__": main()
