"""Recoverable single-host execution coordinator."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from execution_contracts import (
    ArtifactAcknowledgement, ExecutionIntent, ExecutionResult, ExecutionStatus,
    canonical_json,
)
from execution_contracts.diagnostics import build_diagnostics

from .config import Settings
from .host_resources import free_disk_bytes, read_mem_available_bytes
from .journal import AdmissionRejected, ArtifactStorageFull, IdempotencyConflict, JobJournal, TERMINAL
from .inputs import InputQuotaExceeded, InputRejected, InputStore
from .podman_driver import ExportRejected, PodmanDriver, PodmanError
from .retention import prune_acknowledged_older_than


logger = logging.getLogger("lynewright.executor")

WAITING_FOR_MEMORY = "waiting for host memory"
WAITING_FOR_DISK = "waiting for disk space"


class UnsupportedPolicy(ValueError):
    pass


class ClaimLost(RuntimeError):
    pass


class WorkerStopping(RuntimeError):
    pass


class ExecutionEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.journal = JobJournal(
            settings.data_dir,
            max_pending_jobs=settings.max_pending_jobs,
            max_concurrent_jobs=settings.max_concurrent_jobs,
            max_reserved_workspace_bytes=settings.max_reserved_workspace_bytes,
            max_reserved_memory_bytes=settings.max_reserved_memory_bytes,
            max_artifact_storage_bytes=settings.max_artifact_storage_bytes,
        )
        self.driver = PodmanDriver(
            settings.data_dir,
            executable=os.getenv("LYNEWRIGHT_EXECUTOR_PODMAN", "podman"),
            tail_bytes=settings.capture_tail_bytes,
            memory_swap_allowance_bytes=settings.memory_swap_allowance_bytes,
            cpu_shares=settings.job_cpu_shares,
            oom_score_adj=settings.job_oom_score_adj,
            lifetime_margin_seconds=settings.sandbox_lifetime_margin_seconds,
        )
        self.inputs = InputStore(settings)
        self.owner = f"executor-{os.getpid()}-{threading.get_native_id()}"
        self._pid = os.getpid()
        self._last_cleanup_sweep = 0.0
        self._last_artifact_prune: float | None = None
        # Host probes are attributes so tests and unusual hosts can replace them.
        self.read_mem_available = read_mem_available_bytes
        self.read_free_disk = lambda: free_disk_bytes(settings.data_dir)

    def validate_runtime(self) -> None:
        self.driver.validate_runtime()
        self.inputs.validate_runtime()

    def _policy(self, intent: ExecutionIntent) -> dict[str, Any]:
        if intent.image not in self.settings.allowed_images:
            raise UnsupportedPolicy("Requested image digest is not approved for this executor scope.")
        try:
            input_bindings = self.inputs.bindings(intent.input_artifacts)
        except InputRejected as exc:
            raise UnsupportedPolicy(str(exc)) from exc
        if intent.network_profile != "offline":
            raise UnsupportedPolicy("Only the server-owned offline network profile is available.")
        if intent.secret_profiles:
            raise UnsupportedPolicy("Secret profiles are not available in the offline executor slice.")
        resources = intent.resources
        bounds = (
            (resources.cpu_millis, self.settings.max_cpu_millis, "CPU"),
            (resources.memory_bytes, self.settings.max_memory_bytes, "memory"),
            (resources.process_limit, self.settings.max_processes, "process count"),
            (resources.workspace_bytes, self.settings.max_workspace_bytes, "workspace"),
            (resources.log_bytes, self.settings.max_log_bytes, "log"),
            (resources.wall_time_seconds, self.settings.max_wall_time_seconds, "wall time"),
        )
        for requested, maximum, label in bounds:
            if requested > maximum:
                raise UnsupportedPolicy(f"Requested {label} exceeds this executor's authorized limit.")
        if len(intent.outputs.paths) > self.settings.max_output_files:
            raise UnsupportedPolicy("Selected output count exceeds this executor's authorized limit.")
        if intent.outputs.max_file_bytes > self.settings.max_output_file_bytes:
            raise UnsupportedPolicy("Requested per-file output limit exceeds this executor's authorized limit.")
        if intent.outputs.max_total_bytes > self.settings.max_output_total_bytes:
            raise UnsupportedPolicy("Requested total output limit exceeds this executor's authorized limit.")
        return {
            "policy_version": 1,
            "image_digest": intent.image,
            "network": "none",
            "secrets": "none",
            "container_user": "65532:65532",
            "rootless_runtime": "podman",
            "read_only_root": True,
            "capabilities": [],
            "no_new_privileges": True,
            "logs": "bounded_tail" if self.settings.capture_tail_bytes else "discarded",
            "resources": resources.model_dump(mode="json"),
            "outputs": intent.outputs.model_dump(mode="json"),
            "inputs": [{key: item[key] for key in ("destination", "sha256", "bytes", "artifact_id")} for item in input_bindings],
            "side_effect_classification": intent.side_effect_classification,
        }

    def submit(self, intent: ExecutionIntent) -> tuple[dict[str, Any], bool]:
        if intent.input_artifacts:
            try:
                # Retention holds the same lock across its journal snapshot
                # and deletions. It cannot race validation-to-admission.
                with self.inputs.acquire():
                    return self._submit_locked(intent)
            except InputQuotaExceeded as exc:
                raise AdmissionRejected(str(exc)) from exc
        return self._submit_locked(intent)

    def _submit_locked(self, intent: ExecutionIntent) -> tuple[dict[str, Any], bool]:
        try:
            return self._journal_submit(intent)
        except ArtifactStorageFull as exc:
            # Retained exports fill the cap. Release exports the recipient has
            # already imported and acknowledged, oldest first, then try once
            # more; unacknowledged exports are never removed.
            if not self._release_acknowledged_exports(exc.needed_bytes):
                raise
            return self._journal_submit(intent)

    def _journal_submit(self, intent: ExecutionIntent) -> tuple[dict[str, Any], bool]:
        return self.journal.submit(
            intent=intent,
            scope=self.settings.scope,
            policy_factory=lambda: self._admit_new_job(intent),
        )

    def _admit_new_job(self, intent: ExecutionIntent) -> dict[str, Any]:
        """Runs only for a new job; a repeated submit returns the existing one."""
        policy = self._policy(intent)
        minimum = self.settings.min_free_disk_bytes
        if minimum > 0:
            free = self.read_free_disk()
            if free is not None and free < minimum:
                raise AdmissionRejected(
                    "Executor host disk space is below the configured minimum; free space and retry.",
                )
        return policy

    def _release_acknowledged_exports(self, needed_bytes: int) -> bool:
        minimum_age = self.settings.artifact_pressure_min_age_seconds
        if minimum_age < 0:
            return False
        try:
            result = prune_acknowledged_older_than(self.journal, seconds=minimum_age, max_bytes=needed_bytes)
        except Exception:
            logger.exception("Acknowledged exports could not be pruned to admit a new job")
            return False
        if int(result["bytes"]) > 0:
            logger.info(
                "Pruned %s acknowledged export bytes from %s jobs to admit a new job",
                result["bytes"], result["jobs"],
            )
        return int(result["bytes"]) > 0

    def _host_wait(self, memory_bytes: int) -> tuple[str, dict[str, Any]] | None:
        """Why the host cannot take a job of this size right now, if it cannot."""
        minimum = self.settings.min_free_disk_bytes
        if minimum > 0:
            free = self.read_free_disk()
            if free is not None and free < minimum:
                return WAITING_FOR_DISK, {"free_bytes": free, "required_free_bytes": minimum}
        reserve = self.settings.host_memory_reserve_bytes
        if reserve >= 0:
            available = self.read_mem_available()
            # None: this platform has no /proc/meminfo MemAvailable; skip.
            if available is not None and available < memory_bytes + reserve:
                return WAITING_FOR_MEMORY, {
                    "available_bytes": available, "required_bytes": memory_bytes + reserve,
                }
        return None

    @staticmethod
    def _queued_seconds(job: dict[str, Any]) -> float | None:
        try:
            created = datetime.fromisoformat(str(job["created_at"]))
            if created.tzinfo is None:
                return None
            return max(0.0, time.time() - created.timestamp())
        except (KeyError, TypeError, ValueError, OverflowError):
            return None

    def admit_start(self, job: dict[str, Any]) -> bool:
        """Decide whether a freshly claimed job may start now.

        Only a job that never started is gated; recovery of a job that already
        has (or may have) a sandbox always proceeds. Returns False when the
        job was put back in the queue or failed for waiting too long.
        """
        if job["lifecycle"] != "accepted" or job["phase"] != "accepted" or job.get("sandbox_id"):
            return True
        job_id, token = job["job_id"], job["claim_token"]
        try:
            memory_bytes = int(job["intent"]["resources"]["memory_bytes"])
        except (KeyError, TypeError, ValueError):
            return True
        waiting = self._host_wait(memory_bytes)
        limit = self.settings.max_queue_wait_seconds
        queued = self._queued_seconds(job)
        if limit > 0 and queued is not None and queued >= limit:
            held = waiting[0] if waiting else self.journal.admission_wait_reason(job_id)
            reason = "queue_wait_exceeded" + ("_" + held.replace(" ", "_") if held else "")
            self.journal.record_event(job_id, "queue_wait_exceeded", {
                "queued_seconds": int(queued), "limit_seconds": limit, "held_for": held or "earlier jobs",
            })
            diagnostics = self._diagnostics_for_result(
                job, lifecycle="failed", reason=reason, category="admission_rejected", disabled=True,
            )
            result = self._make_result(job, lifecycle="failed", reason=reason, diagnostics=diagnostics, cleanup_state="complete")
            self._finalize(job, token=token, result=result)
            logger.warning("Executor job %s failed after %s s in the queue (%s)", job_id, int(queued), held or "earlier jobs")
            return False
        if waiting is None:
            self.journal.admission_cleared(job_id, token=token)
            return True
        reason, detail = waiting
        if self.journal.defer(
            job_id, token=token, retry_after_seconds=self.settings.admission_recheck_seconds,
            reason=reason, detail=detail,
        ):
            logger.info("Executor job %s stays queued: %s", job_id, reason)
        return False

    def status(self, job_id: str) -> dict[str, Any] | None:
        job = self.journal.get(job_id, self.settings.scope)
        if job is None:
            return None
        return ExecutionStatus(
            schema_version=1,
            job_id=job["job_id"], lifecycle=job["lifecycle"],
            latest_event_sequence=job["latest_event_sequence"],
            created_at=job["created_at"], updated_at=job["updated_at"], policy=job["policy"],
            recovery_state=job["recovery_state"], cleanup_state=job["cleanup_state"],
        ).model_dump(mode="json")

    def wait_reason(self, job_id: str) -> str:
        """Why a queued job is being held back by the host; empty otherwise."""
        job = self.journal.get(job_id, self.settings.scope)
        if job is None or job["lifecycle"] != "accepted":
            return ""
        return self.journal.admission_wait_reason(job_id)

    def result(self, job_id: str) -> dict[str, Any] | None:
        return self.journal.result(job_id, self.settings.scope)

    def cancel(self, job_id: str) -> dict[str, Any] | None:
        job = self.journal.request_cancel(job_id, self.settings.scope)
        if job is None:
            return None
        return self.status(job_id)

    def artifact(self, job_id: str, path: str) -> dict[str, Any] | None:
        return self.journal.get_artifact(job_id, path, self.settings.scope)

    def acknowledge(self, acknowledgement: ArtifactAcknowledgement) -> dict[str, Any] | None:
        return self.journal.acknowledge_artifacts(acknowledgement, scope=self.settings.scope)

    def _make_result(
        self,
        job: dict[str, Any],
        *,
        lifecycle: str,
        reason: str,
        diagnostics: str,
        exit_code: int | None = None,
        manifest: Any = None,
        manifest_hash: str | None = None,
        export_status: str = "none",
        cleanup_state: str = "pending",
    ) -> ExecutionResult:
        return ExecutionResult(
            schema_version=1,
            job_id=job["job_id"],
            lifecycle=lifecycle,
            exit_code=exit_code,
            signal=(-exit_code if exit_code is not None and exit_code < 0 else None),
            reason=reason,
            started_at=job.get("started_at"),
            completed_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
            export_status=export_status,
            manifest=manifest,
            manifest_sha256=manifest_hash,
            applied_policy=job["policy"],
            containment_evidence={
                "configured": {
                    "rootless_podman": True,
                    "network_none": True,
                    "read_only_root": True,
                    "task_capabilities_dropped": True,
                    "wrapper_capabilities": ["SETUID", "SETGID", "SETPCAP"],
                    "no_new_privileges": True,
                    "bounded_tmpfs_workspace": True,
                    "bounded_pids_cpu_memory_and_wall_time": True,
                    "task_stdout_stderr": "bounded_redacted_tail" if job.get("policy", {}).get("logs") == "bounded_tail" else "discarded",
                    "managed_inputs_read_only": bool(job["policy"].get("inputs")),
                },
                "observed": {"sandbox_id": job.get("sandbox_id") or None},
            },
            measurements={"cpu_millis": None, "memory_bytes": None, "peak_processes": None, "source": None},
            diagnostics=diagnostics,
            cleanup_state=cleanup_state,
        )

    @staticmethod
    def _signal_number(exit_code: int | None) -> int | None:
        if exit_code is None:
            return None
        if exit_code < 0:
            return -exit_code
        if 128 < exit_code <= 192:
            return exit_code - 128
        return None

    def _read_diagnostic_evidence(
        self,
        job: dict[str, Any],
        *,
        disabled: bool = False,
        wait_for_done: bool = False,
    ) -> dict[str, Any]:
        evidence: dict[str, Any] = {
            "stdout_tail": b"", "stderr_tail": b"", "log_capture": "disabled", "oom_killed": False,
        }
        if not job.get("sandbox_id"):
            return evidence

        name = job["sandbox_name"]
        limit = self.settings.capture_tail_bytes
        if wait_for_done and limit and not disabled:
            deadline = time.monotonic() + 5
            while True:
                try:
                    done = self.driver.read_log_file(name, "done")
                except Exception:
                    done = None
                if done is not None or time.monotonic() >= deadline:
                    break
                time.sleep(0.05)

        read_failed = False
        values: dict[str, bytes | None] = {}
        for file_name in ("capture", "stdout.tail", "stderr.tail"):
            try:
                values[file_name] = self.driver.read_log_file(name, file_name)
            except Exception:
                values[file_name] = None
                read_failed = True

        try:
            state = self.driver.inspect(name, expected_job_id=job["job_id"]) or {}
        except Exception:
            state = {}
        try:
            oom_events = self.driver.read_oom_killed(name)
        except Exception:
            oom_events = None
        evidence["oom_killed"] = bool(state.get("oom_killed")) or oom_events is True

        if disabled or not limit:
            return evidence
        marker = values["capture"]
        capture_state = marker.decode("ascii", "replace").strip() if marker is not None else ""
        if capture_state == "captured":
            evidence["log_capture"] = "failed" if read_failed or values["stdout.tail"] is None or values["stderr.tail"] is None else "captured"
            evidence["stdout_tail"] = values["stdout.tail"] or b""
            evidence["stderr_tail"] = values["stderr.tail"] or b""
        elif capture_state == "unavailable_in_image":
            evidence["log_capture"] = "unavailable_in_image"
        elif capture_state == "disabled":
            evidence["log_capture"] = "disabled"
        else:
            evidence["log_capture"] = "failed"
        return evidence

    def _diagnostics_for_result(
        self,
        job: dict[str, Any],
        *,
        lifecycle: str,
        reason: str,
        exit_code: int | None = None,
        evidence: dict[str, Any] | None = None,
        category: str | None = None,
        disabled: bool = False,
        wait_for_done: bool = False,
    ) -> str:
        evidence = evidence or self._read_diagnostic_evidence(
            job, disabled=disabled, wait_for_done=wait_for_done,
        )
        signal = self._signal_number(exit_code)
        if category is None:
            if evidence["oom_killed"]:
                category = "oom"
            elif reason == "wall_time_exceeded":
                category = "timeout"
            elif reason == "cancelled" or lifecycle == "cancelled":
                category = "cancelled"
            elif signal is not None:
                category = "signal"
            elif exit_code not in (None, 0):
                category = "nonzero_exit"
            elif lifecycle == "succeeded" or exit_code == 0:
                category = "succeeded"
            elif reason == "artifact_export_rejected":
                category = "export_rejected"
            elif reason == "input_artifact_unavailable_or_corrupt":
                category = "input_rejected"
            elif reason in {"sandbox_creation_failed", "sandbox_start_failed"}:
                category = "sandbox_error"
            else:
                category = "indeterminate"
        return build_diagnostics(
            category=category,
            exit_code=exit_code,
            signal=signal,
            oom_killed=evidence["oom_killed"],
            timed_out=category == "timeout",
            stdout_tail=evidence["stdout_tail"],
            stderr_tail=evidence["stderr_tail"],
            log_capture=evidence["log_capture"],
            image_digest=job.get("policy", {}).get("image_digest", ""),
            job_id=job["job_id"],
            tail_bytes_limit=self.settings.capture_tail_bytes,
        )

    def _finalize(self, job: dict[str, Any], *, token: str, result: ExecutionResult) -> None:
        finalized = self.journal.finalize(job["job_id"], token=token, result=result)
        if finalized is None:
            return
        current = self.journal.get(job["job_id"], self.settings.scope) or job
        if current["lifecycle"] not in TERMINAL:
            return
        self._cleanup_job(current)

    def _cleanup_job(self, job: dict[str, Any]) -> None:
        if job["lifecycle"] == "indeterminate":
            # Kept for inspection; cleanup_sweep removes the sandbox after
            # indeterminate_sandbox_ttl_seconds.
            self.journal.set_cleanup(job["job_id"], state="pending")
            return
        if not job.get("sandbox_id"):
            self.driver.clear_staging(job["job_id"])
            self.journal.set_cleanup(job["job_id"], state="complete")
            return
        try:
            self.driver.remove(job["sandbox_name"], expected_job_id=job["job_id"])
            self.driver.clear_staging(job["job_id"])
            self.journal.set_cleanup(job["job_id"], state="complete")
        except Exception:
            logger.exception("Sandbox cleanup is pending for %s", job["job_id"])
            self.journal.set_cleanup(job["job_id"], state="failed")

    def _expire_indeterminate_sandbox(self, job: dict[str, Any]) -> None:
        """Release a stuck sandbox after its TTL; the journal record stays."""
        ttl = self.settings.indeterminate_sandbox_ttl_seconds
        if ttl <= 0:
            return
        stamp = (job.get("result") or {}).get("completed_at") or job.get("updated_at")
        try:
            ended = datetime.fromisoformat(str(stamp))
            if ended.tzinfo is None:
                return
            age = time.time() - ended.timestamp()
        except (TypeError, ValueError, OverflowError):
            return
        if age < ttl:
            return
        job_id = job["job_id"]
        try:
            # remove() verifies the ownership labels before deleting anything
            # and is a no-op when the sandbox is already gone.
            self.driver.remove(job["sandbox_name"], expected_job_id=job_id)
            self.driver.clear_staging(job_id)
        except Exception:
            logger.exception("Indeterminate sandbox removal is pending for %s", job_id)
            return
        self.journal.record_event(job_id, "indeterminate_sandbox_removed", {
            "reason": "indeterminate_sandbox_ttl_elapsed", "ttl_seconds": ttl,
            "journal_record": "retained", "note": "sandbox and its workspace were removed; outputs not exported are gone",
        })
        self.journal.set_cleanup(job_id, state="complete")
        logger.warning("Removed the sandbox of indeterminate job %s after %s s; its journal record is kept", job_id, int(age))

    def _prune_acknowledged_exports(self) -> None:
        ttl = self.settings.acknowledged_artifact_ttl_seconds
        if ttl <= 0:
            return
        now = time.monotonic()
        if (self._last_artifact_prune is not None
                and now - self._last_artifact_prune < self.settings.artifact_prune_interval_seconds):
            return
        self._last_artifact_prune = now
        try:
            result = prune_acknowledged_older_than(self.journal, seconds=ttl)
        except Exception:
            logger.exception("Periodic pruning of acknowledged exports failed")
            return
        if int(result["jobs"]):
            logger.info("Pruned %s acknowledged export bytes from %s jobs", result["bytes"], result["jobs"])

    def cleanup_sweep(self) -> None:
        for job in self.journal.pending_cleanup():
            if job["lifecycle"] == "indeterminate":
                self._expire_indeterminate_sandbox(job)
                continue
            self._cleanup_job(job)
        self._prune_acknowledged_exports()
        # Includes already-cleaned terminal jobs from before staging cleanup
        # was introduced, and crashes between finalization and staging removal.
        for stage in self.driver.staging_dir.iterdir():
            if not stage.name.startswith("ej_"):
                continue
            job = self.journal.get(stage.name, self.settings.scope)
            if job is not None and job["lifecycle"] in TERMINAL:
                self.driver.clear_staging(job["job_id"])

    def _refresh_claim(self, job: dict[str, Any]) -> None:
        if not self.journal.renew(job["job_id"], token=job["claim_token"], lease_seconds=self.settings.claim_lease_seconds):
            raise ClaimLost("Executor job claim was fenced by a newer owner.")

    def _create_or_recover(self, job: dict[str, Any], intent: ExecutionIntent) -> dict[str, Any] | None:
        job_id, token = job["job_id"], job["claim_token"]
        if job["lifecycle"] == "accepted":
            if not self.journal.transition(job_id, token=token, lifecycle="preparing", phase="preparing"):
                raise ClaimLost("Executor job claim was lost before preparation.")
            job["lifecycle"] = "preparing"
        state = self.driver.inspect(job["sandbox_name"], expected_job_id=job_id)
        if job["phase"] in {"task_finished", "exporting"}:
            if state is None and not job.get("manifest"):
                reason = "sandbox_missing_before_artifact_commit"
                diagnostics = self._diagnostics_for_result(job, lifecycle="indeterminate", reason=reason, disabled=True)
                result = self._make_result(job, lifecycle="indeterminate", reason=reason, diagnostics=diagnostics)
                self._finalize(job, token=token, result=result)
                return None
            return state or {"state": "removed", "id": job.get("sandbox_id")}
        if state is not None and not job.get("sandbox_id"):
            if not self.journal.record_sandbox(job_id, token=token, sandbox_id=state["id"]):
                raise ClaimLost("Executor job claim was lost while reconciling a newly created sandbox.")
            job["sandbox_id"] = state["id"]
        if state is None:
            if job["phase"] not in {"accepted", "preparing", "container_create_intent"}:
                reason = "sandbox_missing_after_execution_may_have_started"
                diagnostics = self._diagnostics_for_result(job, lifecycle="indeterminate", reason=reason, disabled=True)
                result = self._make_result(job, lifecycle="indeterminate", reason=reason, diagnostics=diagnostics, cleanup_state="pending")
                self._finalize(job, token=token, result=result)
                return None
            if self.journal.cancellation_requested(job_id):
                reason = "cancelled_before_sandbox_start"
                diagnostics = self._diagnostics_for_result(job, lifecycle="cancelled", reason=reason, disabled=True)
                result = self._make_result(job, lifecycle="cancelled", reason=reason, diagnostics=diagnostics, cleanup_state="complete")
                self._finalize(job, token=token, result=result)
                return None
            self.journal.set_phase(job_id, token=token, phase="container_create_intent")
            self._refresh_claim(job)
            try:
                try:
                    input_bindings = self.inputs.bindings(intent.input_artifacts)
                except InputRejected:
                    reason = "input_artifact_unavailable_or_corrupt"
                    diagnostics = self._diagnostics_for_result(job, lifecycle="failed", reason=reason, category="input_rejected", disabled=True)
                    result = self._make_result(job, lifecycle="failed", reason=reason, diagnostics=diagnostics, cleanup_state="complete")
                    self._finalize(job, token=token, result=result)
                    return None
                self._refresh_claim(job)
                sandbox_id = self.driver.create(
                    name=job["sandbox_name"], job_id=job_id,
                    generation=job["claim_generation"], intent=intent,
                    input_bindings=input_bindings,
                )
            except PodmanError:
                # The CLI can time out after Podman has persisted the create.
                # Inspect the deterministic name before deciding whether an
                # unstarted owned container needs cleanup.
                created = self.driver.inspect(job["sandbox_name"], expected_job_id=job_id)
                if created is not None:
                    if created["state"] != "created":
                        raise
                    if not self.journal.record_sandbox(job_id, token=token, sandbox_id=created["id"]):
                        raise ClaimLost("Executor job claim was lost while recovering a created sandbox.")
                    job["sandbox_id"] = created["id"]
                reason = "sandbox_creation_failed"
                diagnostics = self._diagnostics_for_result(job, lifecycle="failed", reason=reason, category="sandbox_error", disabled=True)
                result = self._make_result(
                    job, lifecycle="failed", reason=reason, diagnostics=diagnostics,
                    export_status="none", cleanup_state="pending" if job.get("sandbox_id") else "complete",
                )
                self._finalize(job, token=token, result=result)
                return None
            if not self.journal.record_sandbox(job_id, token=token, sandbox_id=sandbox_id):
                raise ClaimLost("Executor job claim was lost after sandbox creation.")
            job["sandbox_id"] = sandbox_id
            self.journal.set_phase(job_id, token=token, phase="container_created")
            state = self.driver.inspect(job["sandbox_name"], expected_job_id=job_id)
        if state is None:
            raise PodmanError("Created sandbox is not visible to the runtime yet.")
        if state["state"] == "created":
            if self.journal.cancellation_requested(job_id):
                reason = "cancelled_before_sandbox_start"
                diagnostics = self._diagnostics_for_result(job, lifecycle="cancelled", reason=reason, disabled=True)
                self.driver.remove(job["sandbox_name"], expected_job_id=job_id)
                job["sandbox_id"] = ""
                result = self._make_result(job, lifecycle="cancelled", reason=reason, diagnostics=diagnostics, cleanup_state="complete")
                self._finalize(job, token=token, result=result)
                return None
            self._refresh_claim(job)
            try:
                self.driver.start(job["sandbox_name"])
            except PodmanError:
                started = self.driver.inspect(job["sandbox_name"], expected_job_id=job_id)
                if started is None or started["state"] not in {"running", "paused"}:
                    reason = "sandbox_start_failed"
                    diagnostics = self._diagnostics_for_result(
                        job, lifecycle="failed", reason=reason, category="sandbox_error", disabled=True,
                    )
                    result = self._make_result(
                        job, lifecycle="failed", reason=reason, diagnostics=diagnostics,
                        export_status="none", cleanup_state="pending",
                    )
                    self._finalize(job, token=token, result=result)
                    return None
                state = started
            self.journal.set_phase(job_id, token=token, phase="container_running")
            if not self.journal.transition(job_id, token=token, lifecycle="running", phase="container_running"):
                raise ClaimLost("Executor job claim was lost as the sandbox started.")
            job["started_at"] = datetime.now(UTC).isoformat(timespec="milliseconds")
        elif state["state"] in {"running", "paused"}:
            self.journal.set_phase(job_id, token=token, phase="container_running", recovery_state="normal")
            if job["lifecycle"] not in {"running", "cancellation_requested"}:
                if not self.journal.transition(job_id, token=token, lifecycle="running", phase="container_running"):
                    raise ClaimLost("Executor job claim was lost while reconciling the sandbox.")
        else:
            reason = "sandbox_stopped_without_completion_receipt"
            diagnostics = self._diagnostics_for_result(
                job, lifecycle="failed", reason=reason, exit_code=int(state["exit_code"]) if state.get("exit_code") is not None else None,
            )
            result = self._make_result(
                job, lifecycle="failed", reason=reason, diagnostics=diagnostics,
                exit_code=int(state["exit_code"]) if state.get("exit_code") is not None else None,
                export_status="none", cleanup_state="pending",
            )
            self._finalize(job, token=token, result=result)
            return None
        return state

    def _read_exit_receipt(self, name: str) -> tuple[int, float] | None:
        value = self.driver.read_status_file(name, "exit")
        if value is None:
            return None
        fields = value.split()
        if len(fields) != 2 or not fields[0].lstrip("-").isdecimal() or not fields[1].isdecimal():
            raise PodmanError("Sandbox completion receipt is malformed.")
        code, completed_epoch = int(fields[0]), float(fields[1])
        if code < 0 or code > 255:
            raise PodmanError("Sandbox completion receipt has an invalid exit code.")
        return code, completed_epoch

    def _wait_for_task(self, job: dict[str, Any], *, stop_event: threading.Event) -> tuple[int | None, str | None, bool]:
        job_id, token, name = job["job_id"], job["claim_token"], job["sandbox_name"]
        # The claimed snapshot predates the start; the journal holds the wall
        # deadline that began when the job first became running.
        current = self.journal.get(job_id, self.settings.scope)
        deadline = float((current or job)["deadline_epoch"])
        poll = self.settings.job_poll_seconds
        renew_after = self.settings.claim_lease_seconds * self.settings.lease_renew_fraction
        term_grace = self.settings.task_term_grace_seconds
        kill_grace = self.settings.task_kill_grace_seconds
        self._refresh_claim(job)
        last_renewal = time.monotonic()
        signal_reason: str | None = None
        signal_sent_at: float | None = None
        kill_sent = False
        while True:
            if stop_event.is_set():
                raise WorkerStopping("Executor worker is shutting down.")
            try:
                receipt = self._read_exit_receipt(name)
            except PodmanError:
                # A full process quota can prevent exec even though the
                # runtime can still pause/remove the complete container.
                receipt = None
            if receipt is not None:
                code, completed_epoch = receipt
                if signal_reason == "wall_time_exceeded" or completed_epoch > deadline:
                    return code, "wall_time_exceeded", False
                if signal_reason == "cancelled" or self.journal.cancellation_requested(job_id):
                    return code, "cancelled", False
                return code, None, False
            now = time.time()
            if signal_reason is None:
                if self.journal.cancellation_requested(job_id):
                    signal_reason = "cancelled"
                elif now >= deadline:
                    signal_reason = "wall_time_exceeded"
                if signal_reason:
                    if not self.driver.signal_task_group(name, signal_name="TERM"):
                        logger.warning("Task TERM was not delivered for %s; bounded fallback will freeze the sandbox", job_id)
                    signal_sent_at = now
            elif signal_sent_at is not None and not kill_sent and now - signal_sent_at >= term_grace:
                if not self.driver.signal_task_group(name, signal_name="KILL"):
                    logger.warning("Task KILL was not delivered for %s; bounded fallback will freeze the sandbox", job_id)
                kill_sent = True
            if signal_sent_at is not None and now - signal_sent_at >= term_grace + kill_grace:
                # Stop waiting even if a task changed its process group or no
                # completion receipt was produced. process() persists this
                # outcome, freezes every descendant, exports, then removes it.
                return None, signal_reason, False
            state = self.driver.inspect(name, expected_job_id=job_id)
            if state is None or state["state"] not in {"running", "paused"}:
                return None, "sandbox_stopped_without_completion_receipt", False
            if time.monotonic() - last_renewal >= renew_after:
                self._refresh_claim(job)
                last_renewal = time.monotonic()
            # Never sleep past the lease renewal, the wall deadline or, once a
            # signal is out, the next escalation step.
            pause = min(poll, renew_after)
            if signal_sent_at is None:
                pause = min(pause, max(0.0, deadline - time.time()))
            else:
                pause = min(pause, term_grace if not kill_sent else kill_grace)
            stop_event.wait(pause)

    def _load_committed_manifest(self, job: dict[str, Any]) -> tuple[Any, str] | None:
        if not job.get("manifest") or not job.get("manifest_sha256"):
            return None
        from execution_contracts import ArtifactManifest
        manifest = ArtifactManifest.model_validate(job["manifest"])
        encoded = canonical_json(manifest)
        if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != job["manifest_sha256"]:
            raise PodmanError("Persisted artifact manifest hash does not match its receipt.")
        artifacts = {item["path"]: item for item in self.journal.list_artifacts(job["job_id"])}
        for entry in manifest.entries:
            artifact = artifacts.get(entry.path)
            if artifact is None:
                raise PodmanError("Persisted artifact receipt is missing from the executor journal.")
            path = (self.settings.data_dir / artifact["storage_path"]).resolve()
            if self.settings.data_dir.resolve() not in path.parents or not path.is_file() or path.is_symlink():
                raise PodmanError("Persisted artifact file failed its storage ownership check.")
            hasher = hashlib.sha256()
            with path.open("rb") as handle:
                while chunk := handle.read(1024 * 1024):
                    hasher.update(chunk)
            digest = hasher.hexdigest()
            if digest != entry.sha256:
                raise PodmanError("Persisted artifact bytes do not match their immutable manifest.")
        return manifest, str(job["manifest_sha256"])

    def _export(self, job: dict[str, Any], intent: ExecutionIntent) -> tuple[Any, str]:
        committed = self._load_committed_manifest(job)
        if committed:
            return committed
        manifest, manifest_hash, artifacts = self.driver.export(
            job_id=job["job_id"], name=job["sandbox_name"], intent=intent,
            attempt=max(1, int(job.get("claim_attempts") or 1)),
        )
        if not self.journal.commit_manifest(
            job["job_id"], token=job["claim_token"], manifest=manifest,
            manifest_hash=manifest_hash, artifacts=artifacts,
        ):
            raise ClaimLost("Executor job claim was lost while committing artifacts.")
        self.driver.clear_staging(job["job_id"])
        return manifest, manifest_hash

    def process(self, job: dict[str, Any], *, stop_event: threading.Event) -> None:
        job_id, token = job["job_id"], job["claim_token"]
        evidence: dict[str, Any] | None = None
        exit_code: int | None = None
        reason: str | None = None
        try:
            intent = ExecutionIntent.model_validate(job["intent"])
            state = self._create_or_recover(job, intent)
            if state is None:
                return
            if job["phase"] in {"task_finished", "exporting"}:
                exit_code, reason = job.get("exit_code"), job.get("exit_reason") or None
            elif state["state"] == "paused":
                reason = "paused_sandbox_without_task_receipt"
                evidence = self._read_diagnostic_evidence(job)
                diagnostics = self._diagnostics_for_result(
                    job, lifecycle="indeterminate", reason=reason, evidence=evidence,
                )
                result = self._make_result(job, lifecycle="indeterminate", reason=reason, diagnostics=diagnostics)
                self._finalize(job, token=token, result=result)
                return
            else:
                exit_code, reason, _ = self._wait_for_task(job, stop_event=stop_event)
                if not self.journal.record_task_outcome(job_id, token=token, exit_code=exit_code, reason=reason):
                    raise ClaimLost("Executor claim was lost before freezing task output.")
            if reason == "sandbox_stopped_without_completion_receipt":
                evidence = self._read_diagnostic_evidence(job)
                diagnostics = self._diagnostics_for_result(
                    job, lifecycle="indeterminate", reason=reason, exit_code=exit_code, evidence=evidence,
                )
                result = self._make_result(
                    job, lifecycle="indeterminate", reason=reason, diagnostics=diagnostics,
                    exit_code=exit_code, cleanup_state="pending",
                )
                self._finalize(job, token=token, result=result)
                return
            evidence = self._read_diagnostic_evidence(job, wait_for_done=True)
            state = self.driver.inspect(job["sandbox_name"], expected_job_id=job_id)
            if state and state["state"] == "running":
                self.driver.pause(job["sandbox_name"])
            if not self.journal.transition(job_id, token=token, lifecycle="exporting", phase="exporting"):
                raise ClaimLost("Executor job claim was lost before artifact export.")
            job["lifecycle"] = "exporting"
            refreshed = self.journal.get(job_id, self.settings.scope)
            if refreshed:
                job.update(refreshed)
                job["claim_token"] = token
            manifest, manifest_hash = self._export(job, intent)
            self._refresh_claim(job)
            if reason == "cancelled":
                lifecycle, final_reason = "cancelled", "cancellation_requested"
            elif reason == "wall_time_exceeded":
                lifecycle, final_reason = "failed", "wall_time_exceeded"
            elif exit_code != 0:
                lifecycle, final_reason = "failed", "task_nonzero_exit"
            elif not manifest.complete:
                lifecycle, final_reason = "failed", "required_output_missing"
            else:
                lifecycle, final_reason = "succeeded", "completed"
            export_status = "committed" if manifest.complete else "incomplete"
            diagnostics = self._diagnostics_for_result(
                job, lifecycle=lifecycle, reason=final_reason, exit_code=exit_code,
                evidence=evidence,
            )
            # The durable manifest survives removal of tmpfs and any restart
            # between termination and the terminal journal transaction.
            self.driver.terminate(job["sandbox_name"], expected_job_id=job_id)
            result = self._make_result(
                job, lifecycle=lifecycle, reason=final_reason, diagnostics=diagnostics, exit_code=exit_code,
                manifest=manifest, manifest_hash=manifest_hash, export_status=export_status,
                cleanup_state="pending",
            )
            self._finalize(job, token=token, result=result)
        except (ClaimLost, WorkerStopping):
            self.journal.release_claim(job_id, token=token, retrying=False)
            if isinstance(stop_event, threading.Event) and stop_event.is_set():
                return
            logger.info("Executor claim for %s was fenced; another owner will reconcile it", job_id)
        except ExportRejected:
            logger.exception("Artifact export was rejected for %s", job_id)
            try:
                self.driver.discard_partial_export(job_id)
            except Exception:
                logger.exception("Partial export cleanup is pending for %s", job_id)
            evidence = evidence or self._read_diagnostic_evidence(job, wait_for_done=True)
            diagnostics = self._diagnostics_for_result(
                job, lifecycle="failed", reason="artifact_export_rejected", exit_code=exit_code,
                evidence=evidence, category="export_rejected",
            )
            result = self._make_result(
                job, lifecycle="failed", reason="artifact_export_rejected", diagnostics=diagnostics,
                export_status="failed", cleanup_state="pending",
            )
            self._finalize(job, token=token, result=result)
        except Exception:
            logger.exception("Executor job %s needs reconciliation", job_id)
            self.journal.release_claim(job_id, token=token, retrying=True)

    def run_forever(self, stop_event: threading.Event) -> None:
        while not stop_event.is_set():
            try:
                now = time.monotonic()
                if now - self._last_cleanup_sweep >= self.settings.cleanup_sweep_interval_seconds:
                    self.cleanup_sweep()
                    self._last_cleanup_sweep = now
                job = self.journal.claim_next(owner=self.owner, lease_seconds=self.settings.claim_lease_seconds)
                if job is None:
                    stop_event.wait(self.settings.poll_seconds)
                    continue
                if not self.admit_start(job):
                    continue
                self.process(job, stop_event=stop_event)
            except Exception:
                logger.exception("Executor worker loop failed")
                stop_event.wait(max(1.0, self.settings.poll_seconds))

