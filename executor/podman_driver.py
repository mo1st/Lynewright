"""Reviewed rootless Podman driver and bounded artifact exporter."""
from __future__ import annotations

import hashlib
import json
import mimetypes
import os
import platform
import selectors
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path, PurePosixPath
from typing import Any

from execution_contracts import ArtifactManifest, ArtifactManifestEntry, ExecutionIntent, canonical_json, validate_relative_path


class PodmanError(RuntimeError):
    pass


class ExportRejected(PodmanError):
    pass


def build_wrapper_script(tail_bytes: int) -> str:
    if not isinstance(tail_bytes, int) or not 0 <= tail_bytes <= 8000:
        raise ValueError("Executor capture tail size must be between 0 and 8000 bytes.")
    capture = (
        "if command -v mkfifo >/dev/null 2>&1 && command -v tail >/dev/null 2>&1 "
        "&& mkfifo /executor-logs/out.fifo /executor-logs/err.fifo 2>/dev/null; then "
        f"tail -c {tail_bytes} < /executor-logs/out.fifo > /executor-logs/stdout.tail & out_reader=$!; "
        f"tail -c {tail_bytes} < /executor-logs/err.fifo > /executor-logs/stderr.tail & err_reader=$!; "
        "capture=captured; else capture=unavailable_in_image; fi; "
    ) if tail_bytes else "capture=disabled; "
    task_output = (
        "if [ \"$capture\" = captured ]; then "
        "setsid setpriv --reuid=65532 --regid=65532 --clear-groups "
        "--inh-caps=-all --ambient-caps=-all --bounding-set=-all -- \"$@\" "
        ">/executor-logs/out.fifo 2>/executor-logs/err.fifo & "
        "else "
        "setsid setpriv --reuid=65532 --regid=65532 --clear-groups "
        "--inh-caps=-all --ambient-caps=-all --bounding-set=-all -- \"$@\" >/dev/null 2>&1 & "
        "fi; "
    ) if tail_bytes else (
        "setsid setpriv --reuid=65532 --regid=65532 --clear-groups "
        "--inh-caps=-all --ambient-caps=-all --bounding-set=-all -- \"$@\" >/dev/null 2>&1 & "
    )
    reader_wait = (
        "if [ \"$capture\" = captured ]; then "
        "( trap 'kill \"$guard_sleep\" 2>/dev/null; exit 0' TERM; sleep 5 & guard_sleep=$!; "
        "wait \"$guard_sleep\"; kill \"$out_reader\" \"$err_reader\" 2>/dev/null ) & reader_guard=$!; "
        "wait \"$out_reader\" 2>/dev/null; wait \"$err_reader\" 2>/dev/null; "
        "kill \"$reader_guard\" 2>/dev/null; wait \"$reader_guard\" 2>/dev/null; fi; "
    ) if tail_bytes else ""
    return (
        "umask 077; set +e; "
        + capture
        + "printf '%s\\n' \"$capture\" > /executor-logs/capture; "
        + task_output
        + "task_pid=$!; "
        + "printf '%s\\n' \"$task_pid\" > /executor-status/pid.tmp && "
        + "mv /executor-status/pid.tmp /executor-status/pid; "
        + "wait \"$task_pid\"; task_rc=$?; "
        + "printf '%s %s\\n' \"$task_rc\" \"$(date +%s)\" > /executor-status/exit.tmp && "
        + "mv /executor-status/exit.tmp /executor-status/exit; "
        + reader_wait
        + "printf '%s\\n' done > /executor-logs/done; "
        + "while :; do sleep 3600; done"
    )


class PodmanDriver:
    def __init__(self, data_dir: Path, *, executable: str = "podman", tail_bytes: int = 3000,
                 memory_swap_allowance_bytes: int = -1, cpu_shares: int = 0,
                 oom_score_adj: int = 0, lifetime_margin_seconds: int = 0) -> None:
        """The resource-profile arguments default to "flag not passed".

        The engine supplies the configured values (executor/config.py); a
        driver built without them behaves exactly like the previous release.
        """
        if not isinstance(tail_bytes, int) or not 0 <= tail_bytes <= 8000:
            raise ValueError("Executor capture tail size must be between 0 and 8000 bytes.")
        for value, label in (
            (memory_swap_allowance_bytes, "swap allowance"), (cpu_shares, "CPU weight"),
            (oom_score_adj, "OOM score adjustment"), (lifetime_margin_seconds, "lifetime margin"),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"Executor sandbox {label} must be an integer.")
        if memory_swap_allowance_bytes < -1:
            raise ValueError("Executor sandbox swap allowance cannot be below -1.")
        if cpu_shares < 0 or not 0 <= oom_score_adj <= 1000 or lifetime_margin_seconds < 0:
            raise ValueError("Executor sandbox batch profile is out of range.")
        self.memory_swap_allowance_bytes = memory_swap_allowance_bytes
        self.cpu_shares = cpu_shares
        self.oom_score_adj = oom_score_adj
        self.lifetime_margin_seconds = lifetime_margin_seconds
        self.data_dir = data_dir.resolve()
        self.executable = executable
        self.tail_bytes = tail_bytes
        self.exports_dir = self.data_dir / "exports"
        self.staging_dir = self.data_dir / "staging"
        self.exports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.staging_dir.mkdir(parents=True, exist_ok=True, mode=0o700)

    def _run(self, args: list[str], *, timeout: float = 30, check: bool = True) -> subprocess.CompletedProcess[bytes]:
        try:
            result = subprocess.run(
                [self.executable, *args], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
            )
        except FileNotFoundError as exc:
            raise PodmanError("Podman executable is unavailable.") from exc
        except subprocess.TimeoutExpired as exc:
            raise PodmanError("Podman control command timed out.") from exc
        if check and result.returncode != 0:
            # Avoid echoing arbitrary image/task text from runtime diagnostics.
            diagnostic = result.stderr.decode("utf-8", "replace")[-1000:]
            raise PodmanError(f"Podman command failed ({result.returncode}): {diagnostic}")
        return result

    def validate_runtime(self) -> None:
        if platform.system() != "Linux":
            raise RuntimeError("The executor requires a Linux host with rootless Podman.")
        result = self._run(["info", "--format", "json"], timeout=20)
        try:
            info = json.loads(result.stdout)
            rootless = bool(info.get("host", {}).get("security", {}).get("rootless"))
        except (ValueError, AttributeError, TypeError) as exc:
            raise RuntimeError("Podman did not return valid host security information.") from exc
        if not rootless:
            raise RuntimeError("Podman must run rootless; refusing a rootful runtime.")

    def inspect(self, name: str, *, expected_job_id: str) -> dict[str, Any] | None:
        result = self._run(["inspect", "--format", "json", name], check=False)
        if result.returncode != 0:
            detail = result.stderr.decode("utf-8", "replace").lower()
            if "no such" in detail or "not found" in detail or "does not exist" in detail or "no container with" in detail:
                return None
            raise PodmanError("Podman could not inspect the owned sandbox.")
        try:
            decoded = json.loads(result.stdout)
            item = decoded[0] if isinstance(decoded, list) else decoded
            labels = item.get("Config", {}).get("Labels", {}) or item.get("Labels", {}) or {}
            state = item.get("State", {})
            if labels.get("lynewright.executor.job") != expected_job_id or labels.get("lynewright.executor.owner") != "lynewright-executor":
                raise PodmanError("Sandbox identity labels do not match the journaled job.")
            return {"id": str(item.get("Id") or ""), "state": str(state.get("Status") or "unknown").lower(), "exit_code": state.get("ExitCode"), "pid": int(state.get("Pid") or 0), "oom_killed": bool(state.get("OOMKilled"))}
        except (ValueError, TypeError, IndexError, AttributeError) as exc:
            raise PodmanError("Podman returned malformed sandbox state.") from exc

    def create(self, *, name: str, job_id: str, generation: int, intent: ExecutionIntent,
               input_bindings: list[dict[str, Any]] | None = None) -> str:
        resources = intent.resources
        args = [
            "create", "--pull=never", "--name", name,
            "--workdir=/work",
            "--label", "lynewright.executor.owner=lynewright-executor",
            "--label", f"lynewright.executor.job={job_id}",
            "--label", f"lynewright.executor.generation={generation}",
            "--network=none", "--read-only", "--user=0:0",
            "--cap-drop=all", "--cap-add=SETUID", "--cap-add=SETGID",
            "--cap-add=SETPCAP",
            "--security-opt=no-new-privileges",
            f"--memory={resources.memory_bytes}",
            f"--cpus={resources.cpu_millis / 1000:.3f}",
            f"--pids-limit={resources.process_limit}",
            f"--tmpfs=/work:rw,nosuid,nodev,size={resources.workspace_bytes},mode=1777",
            # Podman 5.4 rejects uid/gid options in --tmpfs. The default mount
            # owner is container root, which is also the private wrapper user.
            # PID and exit receipts each consume a tmpfs page. A single 4 KiB
            # page leaves exit.tmp empty (ENOSPC) and hides task completion.
            "--tmpfs=/executor-status:rw,noexec,nosuid,nodev,size=16384,mode=0700",
            "--tmpfs=/executor-logs:rw,noexec,nosuid,nodev,size=65536,mode=0700",
        ]
        # Container logs remain discarded; only bounded tails use this tmpfs.
        args.append("--log-driver=none")
        args.extend(self.resource_profile_args(intent))
        bindings = input_bindings or []
        if len(bindings) != len(intent.input_artifacts):
            raise PodmanError("Input bindings do not match the execution intent.")
        for binding, reference in zip(bindings, intent.input_artifacts):
            source = Path(binding["source"])
            root = self.data_dir.resolve() / "input-blobs"
            if (source.is_symlink() or not source.is_absolute() or root not in source.resolve().parents
                    or source.name != reference.sha256 or any(character in str(source) for character in (",", ":", '"', "\n", "\r"))
                    or binding["destination"] != "/inputs/" + reference.mount_path
                    or binding["sha256"] != reference.sha256):
                raise PodmanError("Input mount is not a verified managed blob binding.")
            args.extend(["--mount", "type=bind,source=" + binding["source"]
                         + ",destination=" + binding["destination"] + ",ro=true,noexec,nosuid,nodev"])
        wrapper = build_wrapper_script(self.tail_bytes)
        args.extend(["--entrypoint=/bin/sh", intent.image, "-c", wrapper, "lynewright-executor", *intent.argv])
        result = self._run(args, timeout=60)
        sandbox_id = result.stdout.decode("utf-8", "replace").strip().splitlines()[-1]
        if not sandbox_id:
            raise PodmanError("Podman did not return a sandbox identifier.")
        return sandbox_id

    def resource_profile_args(self, intent: ExecutionIntent) -> list[str]:
        """Batch-profile flags; each one is omitted when its setting disables it."""
        resources = intent.resources
        args: list[str] = []
        if self.memory_swap_allowance_bytes >= 0:
            # --memory-swap is memory plus swap. Without it Podman lets a job
            # swap as much again as its memory limit, tmpfs workspace included.
            args.append(f"--memory-swap={resources.memory_bytes + self.memory_swap_allowance_bytes}")
        if self.cpu_shares > 0:
            args.append(f"--cpu-shares={self.cpu_shares}")
        if self.oom_score_adj > 0:
            args.append(f"--oom-score-adj={self.oom_score_adj}")
        if self.lifetime_margin_seconds > 0:
            # Enforced by the container monitor, so it still applies while the
            # executor process is down. The executor's own deadline fires first.
            args.append(f"--timeout={resources.wall_time_seconds + self.lifetime_margin_seconds}")
        return args

    def start(self, name: str) -> None:
        self._run(["start", name], timeout=30)

    def read_status_file(self, name: str, file_name: str) -> str | None:
        if file_name not in {"pid", "exit"}:
            raise ValueError("Executor status file is invalid.")
        result = self._run(["exec", name, "/bin/cat", f"/executor-status/{file_name}"], timeout=10, check=False)
        if result.returncode != 0:
            return None
        return result.stdout.decode("ascii", "strict").strip()

    def read_log_file(self, name: str, file_name: str) -> bytes | None:
        if file_name not in {"stdout.tail", "stderr.tail", "capture", "done"}:
            raise ValueError("Executor log file is invalid.")
        result = self._run(
            ["exec", name, "/bin/sh", "-c", 'head -c "$1" "/executor-logs/$2"',
             "read-log", str(self.tail_bytes + 1024), file_name],
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            return None
        return result.stdout[: self.tail_bytes + 1024]

    def read_oom_killed(self, name: str) -> bool | None:
        result = self._run(["exec", name, "/bin/cat", "/sys/fs/cgroup/memory.events"], timeout=10, check=False)
        if result.returncode != 0:
            return None
        for line in result.stdout.decode("ascii", "replace").splitlines():
            fields = line.split()
            if len(fields) == 2 and fields[0] == "oom_kill" and fields[1].isdecimal():
                return int(fields[1]) > 0
        return None

    def signal_task_group(self, name: str, *, signal_name: str) -> bool:
        if signal_name not in {"TERM", "KILL"}:
            raise ValueError("Task signal is invalid.")
        try:
            pid_value = self.read_status_file(name, "pid")
            if not pid_value or not pid_value.isdecimal():
                return False
            result = self._run(["exec", "--user=65532:65532", name, "/bin/kill", f"-{signal_name}", "--", f"-{pid_value}"], timeout=10, check=False)
        except PodmanError:
            # Resource exhaustion may prevent exec. The caller must use the
            # runtime-level freeze/removal fallback, rather than wait forever.
            return False
        return result.returncode == 0

    def pause(self, name: str) -> None:
        self._run(["pause", name], timeout=20)

    def terminate(self, name: str, *, expected_job_id: str) -> None:
        """Stop the complete workload, including descendants outside its group."""
        state = self.inspect(name, expected_job_id=expected_job_id)
        if state is None:
            return
        if state["state"] in {"running", "paused"}:
            # Removal also works for a paused sandbox and releases its tmpfs.
            # Call only after required artifacts have been committed.
            self._run(["rm", "--force", name], timeout=30)
        state = self.inspect(name, expected_job_id=expected_job_id)
        if state is not None and state["state"] in {"running", "paused"}:
            raise PodmanError("Sandbox termination was not confirmed.")

    def remove(self, name: str, *, expected_job_id: str) -> None:
        state = self.inspect(name, expected_job_id=expected_job_id)
        if state is None:
            return
        self._run(["rm", "--force", name], timeout=30)

    @staticmethod
    def _safe_job_id(job_id: str) -> str:
        if not job_id.startswith("ej_") or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_" for char in job_id):
            raise ExportRejected("Job identifier is invalid for artifact storage.")
        return job_id

    def _remove_staging(self, job_id: str) -> Path:
        self.clear_staging(job_id)
        stage = self.staging_dir / self._safe_job_id(job_id)
        stage.mkdir(mode=0o700)
        return stage

    def clear_staging(self, job_id: str) -> None:
        safe_id = self._safe_job_id(job_id)
        stage = self.staging_dir / safe_id
        if stage.exists() or stage.is_symlink():
            if stage.is_symlink() or stage.resolve().parent != self.staging_dir.resolve():
                raise ExportRejected("Executor staging directory failed its ownership check.")
            shutil.rmtree(stage)

    def snapshot_workspace(self, name: str, destination: Path, *, job_id: str, max_bytes: int, workspace_bytes: int) -> None:
        """Copy a frozen workspace as a bounded archive, without container exec."""
        state = self.inspect(name, expected_job_id=job_id)
        if state is None or state["state"] != "paused" or state["pid"] <= 1:
            raise PodmanError("Workspace export requires an owned paused sandbox.")
        pid = state["pid"]
        with open(f"/proc/{pid}/stat", encoding="ascii") as handle:
            start_ticks = handle.read().rsplit(")", 1)[1].split()[19]
        process = subprocess.Popen(
            [self.executable, "unshare", sys.executable,
             str(Path(__file__).with_name("snapshot.py").resolve()),
             str(pid), start_ticks, str(workspace_bytes)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 60
        total = 0
        try:
            assert process.stdout is not None
            with selectors.DefaultSelector() as selector, destination.open("xb") as output:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise PodmanError("Workspace snapshot timed out.")
                    if not selector.select(min(remaining, 1)):
                        continue
                    chunk = os.read(process.stdout.fileno(), 1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise ExportRejected("Workspace archive exceeds its snapshot bound.")
                    output.write(chunk)
            if process.wait(timeout=max(0.1, deadline - time.monotonic())) != 0:
                raise ExportRejected("Frozen workspace failed its bounded snapshot checks.")
            current = self.inspect(name, expected_job_id=job_id)
            if current is None or current["state"] != "paused" or current["pid"] != pid:
                raise PodmanError("Sandbox identity changed during snapshot.")
        except subprocess.TimeoutExpired as exc:
            raise PodmanError("Workspace snapshot timed out.") from exc
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            if process.stdout is not None:
                process.stdout.close()

    def selected_files(self, archive_path: Path, destination: Path, intent: ExecutionIntent) -> dict[str, Path]:
        """Read regular files only; never extract archive paths or link targets."""
        selected = set(intent.outputs.paths)
        found: dict[str, Path] = {}
        seen: set[str] = set()
        total = 0
        try:
            with tarfile.open(archive_path, mode="r|") as archive:
                for index, member in enumerate(archive):
                    if index >= 4096:
                        raise ExportRejected("Workspace archive contains too many entries.")
                    name = member.name
                    name = validate_relative_path(name.rstrip("/") if member.isdir() else name)
                    if name in seen or not (member.isdir() or member.isreg()) or member.issparse():
                        raise ExportRejected("Workspace archive contains duplicate, linked or special entries.")
                    seen.add(name)
                    if member.isdir():
                        continue
                    if name not in selected:
                        continue
                    if member.size > intent.outputs.max_file_bytes or total + member.size > intent.outputs.max_total_bytes:
                        raise ExportRejected("Selected output exceeds its size policy.")
                    # Use flat host-side names; archive paths never select a host path.
                    output_path = destination / str(len(found))
                    incoming = archive.extractfile(member)
                    if incoming is None:
                        raise ExportRejected("Selected archive entry has no readable bytes.")
                    copied = 0
                    with incoming, output_path.open("xb") as output:
                        while chunk := incoming.read(1024 * 1024):
                            copied += len(chunk)
                            if copied > member.size:
                                raise ExportRejected("Selected output exceeds its declared size.")
                            output.write(chunk)
                    if copied != member.size:
                        raise ExportRejected("Selected output archive is incomplete.")
                    total += copied
                    found[name] = output_path
        except (tarfile.TarError, ValueError) as exc:
            raise ExportRejected("Workspace archive is invalid.") from exc
        return found

    def discard_partial_export(self, job_id: str) -> None:
        safe_id = self._safe_job_id(job_id)
        stage = self.staging_dir / safe_id
        output = self.exports_dir / safe_id
        for candidate, root in ((stage, self.staging_dir), (output, self.exports_dir)):
            if not candidate.exists():
                continue
            if candidate.is_symlink() or candidate.resolve().parent != root.resolve():
                raise ExportRejected("Executor partial export failed its ownership check.")
            shutil.rmtree(candidate)

    def _write_atomic(self, destination: Path, source: Path, *, max_bytes: int) -> tuple[int, str]:
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        safe_root = self.exports_dir.resolve()
        current = destination.parent
        while True:
            if current.is_symlink():
                raise ExportRejected("Artifact storage contains a symlink.")
            resolved = current.resolve()
            if resolved != safe_root and safe_root not in resolved.parents:
                raise ExportRejected("Artifact destination escaped private export storage.")
            if resolved == safe_root:
                break
            if current == current.parent:
                raise ExportRejected("Artifact destination escaped private export storage.")
            current = current.parent
        temporary = destination.parent / f".{destination.name}.{uuid.uuid4().hex}.part"
        digest = hashlib.sha256()
        total = 0
        try:
            with source.open("rb") as input_file, temporary.open("xb") as output_file:
                while chunk := input_file.read(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ExportRejected("Selected output exceeds its file-size policy.")
                    digest.update(chunk)
                    output_file.write(chunk)
                output_file.flush()
                os.fsync(output_file.fileno())
            os.replace(temporary, destination)
            directory_fd = os.open(destination.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        return total, digest.hexdigest()

    def export(self, *, job_id: str, name: str, intent: ExecutionIntent, attempt: int = 1) -> tuple[ArtifactManifest, str, list[dict[str, Any]]]:
        safe_id = self._safe_job_id(job_id)
        stage = self._remove_staging(safe_id)
        selected_stage = stage / "files"
        selected_stage.mkdir(mode=0o700)
        archive_path = stage / "workspace.tar"
        self.snapshot_workspace(
            name, archive_path, job_id=job_id,
            max_bytes=intent.resources.workspace_bytes + 8_388_608,
            workspace_bytes=intent.resources.workspace_bytes,
        )
        selected_files = self.selected_files(archive_path, selected_stage, intent)
        job_export = self.exports_dir / safe_id
        if job_export.exists() and (job_export.is_symlink() or job_export.resolve().parent != self.exports_dir.resolve()):
            raise ExportRejected("Executor export directory failed its ownership check.")
        job_export.mkdir(parents=True, exist_ok=True, mode=0o700)
        entries: list[ArtifactManifestEntry] = []
        artifact_rows: list[dict[str, Any]] = []
        total = 0
        for relative_path in intent.outputs.paths:
            source = selected_files.get(relative_path)
            if source is None:
                continue
            source_size = source.stat().st_size
            if len(entries) >= intent.outputs.max_files:
                raise ExportRejected("Artifact count exceeds output policy.")
            if source_size > intent.outputs.max_file_bytes:
                raise ExportRejected("Selected output exceeds its file-size policy.")
            if total + source_size > intent.outputs.max_total_bytes:
                raise ExportRejected("Artifact bytes exceed output policy.")
            source_info = source.lstat()
            if source.is_symlink() or not source.is_file() or source_info.st_nlink != 1 or source_info.st_size != source_size:
                raise ExportRejected("Copied output failed its regular-file and size checks.")
            destination = job_export.joinpath(*PurePosixPath(relative_path).parts)
            size, digest = self._write_atomic(destination, source, max_bytes=intent.outputs.max_file_bytes)
            if size != source_size:
                raise ExportRejected("Copied output size changed during export.")
            total += size
            content_type = mimetypes.guess_type(relative_path)[0] or "application/octet-stream"
            artifact_ref = f"executor://{safe_id}/{relative_path}"
            entry = ArtifactManifestEntry(
                path=relative_path, content_type=content_type, bytes=size, sha256=digest,
                artifact_ref=artifact_ref, producer=intent.execution_reference,
            )
            entries.append(entry)
            artifact_rows.append({
                "path": relative_path, "sha256": digest, "bytes": size, "content_type": content_type,
                "storage_path": str(destination.relative_to(self.data_dir)), "artifact_ref": artifact_ref,
            })
        found = {entry.path for entry in entries}
        complete = set(intent.outputs.required_paths).issubset(found)
        manifest = ArtifactManifest(schema_version=1, job_id=safe_id, attempt=attempt, complete=complete, entries=entries)
        manifest_hash = hashlib.sha256(canonical_json(manifest).encode("utf-8")).hexdigest()
        return manifest, manifest_hash, artifact_rows

