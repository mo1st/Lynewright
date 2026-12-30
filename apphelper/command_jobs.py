# SPDX-License-Identifier: AGPL-3.0-or-later
"""A command-line program as a small web API. Each job runs in a fresh, closed container and is then removed.

``GET /openapi.json``, ``POST /jobs/{command}``, ``GET /jobs/{id}``, ``GET /jobs/{id}/files/{name}`` and
``DELETE /jobs/{id}``, with the states and fields of templates/cli-wrapper. The person approved the program;
a request only chooses its words, and every word is checked first.
"""
from __future__ import annotations

import email
import io
import json
import mimetypes
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from email.policy import default as email_policy
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urlsplit

from execution_contracts.apps import AppCall, AppCommand, AppPlan, MAX_CALL_BYTES

from . import sandbox
from .capacity import Capacity, clean
from .config import Settings
from .journal import Journal
from .network import Networks
from .podman import Podman, PodmanUnknown, Stopped, _environment, end_process, memory_over
from .run import Runner
from .words import words

JOB = "/job"
DEFAULTS = {"timeout_seconds": 300, "max_output_bytes": 10_000_000, "max_concurrent_jobs": 2}
MAX_OUTPUT_FILES = 200
MAX_PROGRESS = 50
MAX_LINE = 1000
_JOB_ID = {"name": "job_id", "in": "path", "required": True, "schema": {"type": "string"}}


class Refused(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(text)
        self.status = status


@dataclass
class Job:
    id: str
    app_id: str
    command: str
    status: str = "queued"
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    progress: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    error: str = ""


# --- the description -----------------------------------------------------------------------------------

def openapi(title: str, commands: list[AppCommand]) -> dict[str, Any]:
    """The same operations and names that the server uses for a command app."""
    accepted = {"202": {"description": "The job was accepted.", "content": {"application/json": {"schema": {
        "type": "object", "required": ["job_id"], "properties": {"job_id": {"type": "string"}}}}}}}
    texts = {"type": "array", "items": {"type": "string"}}
    state = {"type": "object", "required": ["job_id", "status", "progress", "outputs", "error", "artifacts"], "properties": {
        "job_id": {"type": "string"}, "status": {"type": "string", "enum": ["queued", "running", "done", "failed"]},
        "progress": texts, "outputs": texts, "error": {"type": "string"},
        "artifacts": {"type": "array", "items": {"type": "object", "required": ["name", "url", "content_type"], "properties": {
            "name": {"type": "string"}, "url": {"type": "string"}, "content_type": {"type": "string"}}}}}}
    paths: dict[str, Any] = {}
    for command in commands:
        if not command.enabled:
            continue
        files = {name: {"type": "string", "format": "binary"} for name in words.input_fields(command)}
        values, needed = words.form_fields(command)
        needed = [*needed, *(name for name, spec in command.inputs.items() if spec.get("required", True))]
        paths[f"/jobs/{command.id}"] = {"post": {
            "operationId": f"run_{command.id}", "summary": (command.description or command.id)[:120], "description": command.description,
            "requestBody": {"required": bool(needed), "content": {"multipart/form-data": {"schema": {
                "type": "object", "properties": {**files, **values}, **({"required": needed} if needed else {})}}}},
            "responses": accepted}}
    paths["/jobs/{job_id}"] = {
        "get": {"operationId": "getJob", "summary": "State and results of a job", "parameters": [_JOB_ID],
                "responses": {"200": {"description": "The state of the job.", "content": {"application/json": {"schema": state}}}}},
        "delete": {"operationId": "deleteJob", "summary": "Stop a job and remove its files", "parameters": [_JOB_ID],
                   "responses": {"204": {"description": "Removed."}}}}
    paths["/jobs/{job_id}/files/{name}"] = {"get": {
        "operationId": "getJobFile", "summary": "One file of the results",
        "parameters": [_JOB_ID, {"name": "name", "in": "path", "required": True, "schema": {"type": "string"}}],
        "responses": {"200": {"description": "The file.", "content": {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}}}}}
    return {"openapi": "3.0.3", "info": {"title": title, "version": "1.0.0"}, "paths": paths}


# --- the request ------------------------------------------------------------------------------------------

def read_form(command: AppCommand, body: bytes, content_type: str) -> tuple[Any, dict[str, tuple[str, bytes]]]:
    """The values and the files of a multipart or JSON request."""
    kind = content_type.split(";", 1)[0].strip().lower()
    if not body:
        return {}, {}
    if kind == "application/json":
        try:
            value = json.loads(body)
        except ValueError:
            raise Refused(400, "The request is not valid JSON.") from None
        if not isinstance(value, dict):
            raise Refused(422, "A JSON request is an object with the values.")
        return value["args"] if set(value) == {"args"} and "args" not in command.params else value, {}
    if kind != "multipart/form-data":
        raise Refused(415, "Use multipart/form-data, or application/json when there is no file.")
    try:
        message = email.message_from_bytes(b"MIME-Version: 1.0\r\nContent-Type: " + content_type.encode("ascii") + b"\r\n\r\n" + body, policy=email_policy)
    except (UnicodeEncodeError, ValueError):
        raise Refused(400, "The form could not be read.") from None
    if not message.is_multipart():
        if body.strip() == f"--{message.get_boundary()}--".encode():
            return {}, {}  # A form without any field.
        raise Refused(400, "The form could not be read.")
    texts: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in message.iter_parts():  # type: ignore[attr-defined]
        name = part.get_param("name", header="content-disposition")
        if part.get_content_disposition() != "form-data" or not isinstance(name, str) or not name or name in texts or name in files:
            raise Refused(422, "Every part of the form needs its own name.")
        content = part.get_payload(decode=True) or b""
        if part.get_filename() is not None and name != "args":
            files[name] = (part.get_filename(), content)
            continue
        try:
            texts[name] = content.decode("utf-8")
        except UnicodeDecodeError:
            raise Refused(422, f"{name[:80]} is not a text.") from None
    return words.args_from_fields(command, texts), files


def limits_of(command: AppCommand) -> dict[str, float]:
    return {**DEFAULTS, **{key: value for key, value in command.limits.items() if key in DEFAULTS}}


# --- jobs ---------------------------------------------------------------------------------------------------

class CommandJobs:
    def __init__(self, podman: Podman, networks: Networks, runner: Runner, journal: Journal, capacity: Capacity, settings: Settings, folder: Path):
        self.podman, self.networks, self.runner, self.journal = podman, networks, runner, journal
        self.capacity, self.settings, self.folder = capacity, settings, folder
        self.lock = threading.RLock()
        self.jobs: dict[str, Job] = {}
        self.cancelled: dict[str, threading.Event] = {}
        self.closing = False
        self.pool = ThreadPoolExecutor(settings.max_jobs, thread_name_prefix="job")
        for row in journal.jobs():
            job = Job(**row["job"])
            if job.status in {"queued", "running"}:
                job.status, job.error, job.updated_at = "failed", "The app helper was started again while this job ran. Start the job again.", time.time()
                shutil.rmtree(folder / job.id, ignore_errors=True)
            self.jobs[job.id] = job
            self._keep(job)

    def _keep(self, job: Job) -> None:
        self.journal.put_job(job.id, job.app_id, asdict(job))

    # --- the web API

    def answer(self, app: dict, call: AppCall, body: bytes) -> tuple[int, dict[str, str], bytes]:
        """Status, headers and body for one request."""
        try:
            status, value = self._route(app, call, body)
            if isinstance(value, tuple):
                return status, {"content-type": value[0]}, value[1]
            return status, {"content-type": "application/json"}, b"" if value is None else json.dumps(value).encode()
        except Refused as exc:
            return exc.status, {"content-type": "application/json"}, json.dumps({"detail": str(exc)}).encode()
        except words.CommandInputError as exc:
            return 422, {"content-type": "application/json"}, json.dumps({"detail": str(exc)}).encode()

    def _route(self, app: dict, call: AppCall, body: bytes) -> tuple[int, Any]:
        path = urlsplit(call.path).path
        parts = [unquote(part) for part in path.strip("/").split("/")]
        if call.method in {"GET", "HEAD"} and path in {"/openapi.json", "/health"}:
            return 200, openapi(app["slug"], call.commands) if path == "/openapi.json" else {"status": "ok"}
        if parts[0] != "jobs" or len(parts) < 2:
            raise Refused(404, "There is nothing at this address.")
        if call.method == "POST" and len(parts) == 2:
            command = next((item for item in call.commands if item.id == parts[1] and item.enabled), None)
            if command is None:
                raise Refused(404, "There is no such command, or it is switched off.")
            kind = next((value for name, value in call.headers.items() if name.lower() == "content-type"), "")
            return 202, {"job_id": self.submit(app, command, *read_form(command, body, kind)).id}
        job = self._find(app, parts[1])
        if len(parts) == 2 and call.method in {"GET", "HEAD"}:
            return 200, self.view(job)
        if len(parts) == 2 and call.method == "DELETE":
            self.delete(job)
            return 204, None
        if len(parts) > 3 and parts[2] == "files" and call.method in {"GET", "HEAD"}:
            name = "/".join(parts[3:])
            if job.status != "done" or name not in job.outputs:
                raise Refused(404, "There is no such file.")
            place = self.folder / job.id / str(job.outputs.index(name))
            if not place.is_file():
                raise Refused(404, "This file was removed already.")
            if place.stat().st_size > MAX_CALL_BYTES:
                raise Refused(413, f"The file is larger than {MAX_CALL_BYTES // 1_000_000} MB and cannot be handed over.")
            return 200, (mimetypes.guess_type(name)[0] or "application/octet-stream", place.read_bytes())
        raise Refused(405, "This is not possible here.")

    def _find(self, app: dict, job_id: str) -> Job:
        with self.lock:
            job = self.jobs.get(job_id)
        if job is None or job.app_id != app["app_id"]:
            raise Refused(404, "There is no such job. Finished jobs are removed after a while.")
        return job

    @staticmethod
    def view(job: Job) -> dict[str, Any]:
        done = job.status == "done"
        return {"job_id": job.id, "status": job.status, "progress": job.progress, "outputs": job.outputs if done else [], "error": job.error,
                "artifacts": [{"name": name, "url": f"lynewright-app://{job.app_id}/jobs/{job.id}/files/{quote(name, safe='/')}",
                               "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream"} for name in job.outputs] if done else []}

    def submit(self, app: dict, command: AppCommand, args: Any, files: dict[str, tuple[str, bytes]]) -> Job:
        """Checks everything first; a job that is accepted can only fail in the program itself."""
        words.check_command(command)
        limits = limits_of(command)
        places, contents = {}, {}
        for name, (filename, content) in files.items():
            inside = f"input-{name}{words.check_input_file(command, name, filename, len(content))}"
            places[name], contents[inside] = f"{JOB}/inputs/{inside}", content
        grouped = words.group_inputs(command, places)
        output = words.output_name(command, args)
        argv = words.build_words(command, args, grouped, f"{JOB}/{output}")
        stdin = words.stdin_input(command)
        with self.lock:
            if sum(job.app_id == app["app_id"] and job.command == command.id and job.status in {"queued", "running"}
                   for job in self.jobs.values()) >= limits["max_concurrent_jobs"]:
                raise Refused(429, "This command already runs as often as allowed. Try again when a job is finished.")
            job = Job(secrets.token_hex(16), app["app_id"], command.id)
            self.jobs[job.id] = job
            self.cancelled[job.id] = threading.Event()
        folder = self.folder / job.id
        try:
            folder.mkdir(mode=0o700, parents=True)
            with tarfile.open(folder / "in.tar", "w") as archive:
                for name, content in contents.items():
                    item = tarfile.TarInfo(name)
                    item.size, item.mode = len(content), 0o644
                    archive.addfile(item, io.BytesIO(content))
            given = None
            if stdin and grouped.get(stdin):
                given = folder / "stdin"
                given.write_bytes(contents[grouped[stdin].rsplit("/", 1)[-1]])
            self._keep(job)
            self.pool.submit(self._run, job, app, command, argv, output, given, sum(map(len, contents.values())))
        except BaseException:
            self._forget(job)
            raise
        return job

    def _change(self, job: Job, **values: Any) -> None:
        with self.lock:
            for name, value in values.items():
                setattr(job, name, value)
            job.updated_at = time.time()
            if job.id in self.jobs:
                self._keep(job)

    def _run(self, job: Job, app: dict, command: AppCommand, argv: list[str], output: str, given: Path | None, input_bytes: int) -> None:
        plan, instance = AppPlan.model_validate_json(app["plan_json"]), json.loads(app["instance_json"])
        limits, name = limits_of(command), f"{self.settings.name_prefix}-j-{job.id[:12]}"
        volume, folder, stop = f"{name}-job", self.folder / job.id, self.cancelled[job.id]

        def watch() -> None:
            if stop.is_set():
                raise Stopped("The app helper was started again while this job ran. Start the job again." if self.closing else "The job was cancelled.")

        try:
            self.capacity.wait(name, plan.limits.memory_mb, "This job", watch)
            space = max(plan.limits.temporary_mb, int(input_bytes * 2 + limits["max_output_bytes"]) // sandbox.MEGA + 64)
            self.capacity.check_disk(space, "This job")
            watch()
            self._change(job, status="running")
            self.podman.run("volume", "create", *self.podman.labels("job", app=app["app_id"]), "--opt=o=uid=10001,gid=10001", volume)
            image = app["image_id"].removeprefix("sha256:")
            own_image = plan.mode == "recipe"
            mounts = [f"{volume}:{JOB}:rw,nosuid,nodev"]
            tool = self.networks.tool("files.py", "jobin", json.dumps({"link": own_image}), role="job", keep_input=True, app=app["app_id"], volumes=mounts)
            if own_image:
                # The names of the program are needed for the links, so its image is shown there, read-only.
                tool.insert(tool.index("--rm") + 1, f"--mount=type=image,source={image},destination=/lynewright-image,rw=false")
            with (folder / "in.tar").open("rb") as source:
                self.podman.run(*tool, stdin=source, timeout=300)
            self._program(job, app, plan, instance, name, image, argv, mounts[0], given, limits, space, watch, own_image)
            names = self._collect(job, command, name, output, mounts[0], limits, folder)
            self._change(job, status="done", outputs=names)
        except (Stopped, RuntimeError, OSError, words.CommandInputError) as exc:
            text = "Podman on this computer does not answer. Try again in a few minutes." if isinstance(exc, PodmanUnknown) else str(exc)
            self._change(job, status="failed", outputs=[], error=clean(text, self.runner.hidden.get(job.app_id, []), 1000))
            for place in folder.glob("*"):
                place.unlink(missing_ok=True)
        finally:
            for step in (lambda: self.podman.remove_container(name), lambda: self.podman.remove_volume(volume)):
                try:
                    step()
                except RuntimeError:
                    pass
            self.capacity.give_back(name)
            for leftover in ("in.tar", "stdin", "stdout"):
                (folder / leftover).unlink(missing_ok=True)
            with self.lock:
                self.cancelled.pop(job.id, None)

    def _program(self, job: Job, app: dict, plan: AppPlan, instance: dict, name: str, image: str, argv: list[str], mount: str, given: Path | None,
                 limits: dict, space: int, watch, own_image: bool) -> None:
        """Runs the program once and keeps what it prints, separated and limited."""
        closed = self.networks.find(instance["network"]) if instance.get("network") else None
        choices = self.runner.program_options(app["app_id"], app["slug"], plan, instance, closed, fixed_address=False,
                                              extra={"COLUMNS": "200", "NO_COLOR": "1"})
        choices = [item for item in choices if not item.startswith(("--log-", "--ulimit=fsize", "--stop-timeout"))]
        call = ["run", f"--name={name}", *self.podman.labels("job", app=app["app_id"]), *choices, "--log-driver=none",
                f"--ulimit=fsize={space * sandbox.MEGA}:{space * sandbox.MEGA}", f"--volume={mount}",
                *([f"--workdir={JOB}"] if own_image else []), *(["--interactive"] if given else []),
                *sandbox.program([*plan.argv, *argv] if plan.argv else [], image), *([] if plan.argv else argv)]
        hidden = self.runner.hidden.get(app["app_id"], [])
        count, over = [0], threading.Event()
        last: dict[str, list[str]] = {"stderr": [], "stdout": []}

        def note(label: str, line: bytes) -> None:
            text = clean(line, hidden, MAX_LINE)
            if text.strip():
                with self.lock:
                    job.progress = [*job.progress, f"{label}: {text}"][-MAX_PROGRESS:]
                    last[label] = [*last[label], text][-8:]

        def read(pipe, label: str, save) -> None:
            pending = b""
            while chunk := pipe.read1(65_536):
                count[0] += len(chunk)
                if count[0] > limits["max_output_bytes"]:
                    over.set()
                    continue
                if save:
                    save.write(chunk)
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()[-MAX_LINE * 4:]
                for line in lines[-MAX_PROGRESS:]:
                    note(label, line[:MAX_LINE * 4])
            note(label, pending)

        until, looked = time.monotonic() + limits["timeout_seconds"], time.monotonic()
        with open(given, "rb") if given else open("/dev/null", "rb") as source, (self.folder / job.id / "stdout").open("wb") as printed:
            process = subprocess.Popen([self.podman.program, *call], stdin=source, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       env=_environment(), start_new_session=True)
            readers = [threading.Thread(target=read, args=(process.stdout, "stdout", printed), daemon=True),
                       threading.Thread(target=read, args=(process.stderr, "stderr", None), daemon=True)]
            for reader in readers:
                reader.start()
            try:
                while process.poll() is None:
                    watch()
                    if over.is_set():
                        raise Stopped("The program printed more than max_output_bytes and was stopped.")
                    if time.monotonic() > until:
                        raise Stopped(f"The program did not finish within {limits['timeout_seconds']:g} seconds and was stopped.")
                    if time.monotonic() - looked > max(5, self.settings.disk_check_seconds):
                        looked = time.monotonic()
                        try:
                            used = self.podman.used_mb(f"{name}-job")
                        except (RuntimeError, ValueError):
                            used = 0
                        if used > space:
                            raise Stopped(f"The program used more than {space} MB of disk space and was stopped.")
                    try:
                        process.wait(0.1)
                    except subprocess.TimeoutExpired:
                        pass
            except BaseException:
                self.podman.run("kill", name) if self._exists(name) else None
                end_process(process)
                process.wait()
                raise
            for reader in readers:
                reader.join(10)
        if over.is_set():
            raise Stopped("The program printed more than max_output_bytes and was stopped.")
        facts = self.podman.container(name)
        if facts and memory_over(facts["State"]):
            raise Stopped(f"The program used more than its {plan.limits.memory_mb} MB of memory and was stopped.")
        if process.returncode in {125, 126, 127} and not (facts and facts["State"].get("StartedAt", "").startswith("20")):
            raise Stopped("The program could not be started. " + " ".join(last["stderr"])[-400:])
        if process.returncode:
            # Many programs, such as checkers, write the reason where they write everything else.
            words_of_it = "\n".join(last["stderr"] or last["stdout"]).replace(f"{JOB}/inputs/", "")[-700:]
            raise Stopped(f"The program ended with code {process.returncode}." + (f" It wrote:\n{words_of_it}" if words_of_it else ""))

    def _exists(self, name: str) -> bool:
        try:
            return self.podman.container(name) is not None
        except RuntimeError:
            return False

    def _collect(self, job: Job, command: AppCommand, name: str, output: str, mount: str, limits: dict, folder: Path) -> list[str]:
        """Copies the results out of the job container's volume. They get plain numbers as file names here."""
        kind = command.outputs.get("kind", "file")
        if kind == "none":
            return []
        if kind == "printed":
            (folder / "stdout").replace(folder / "0")
            return [output]
        settings = {"glob": command.outputs.get("glob", "*"), "folder": output if kind == "folder" else "",
                    "max_files": MAX_OUTPUT_FILES, "max_bytes": int(limits["max_output_bytes"])}
        packed = folder / "out.tar"
        with packed.open("wb") as target:
            process = subprocess.run([self.podman.program, *self.networks.tool("files.py", "jobout", json.dumps(settings), role="job", app=job.app_id,
                                                                             volumes=[mount.replace(":rw,", ":ro,")])],
                                     stdin=subprocess.DEVNULL, stdout=target, stderr=subprocess.PIPE, env=_environment(), timeout=300)
        if process.returncode:
            raise Stopped(process.stderr.decode("utf-8", "replace").strip()[-300:] or "The results could not be read.")
        names = []
        with tarfile.open(packed) as archive:
            for item in archive:
                if item.isreg():
                    with archive.extractfile(item) as source, (folder / str(len(names))).open("wb") as target:  # type: ignore[union-attr]
                        shutil.copyfileobj(source, target)
                    names.append(item.name)
        packed.unlink()
        return names

    def _forget(self, job: Job) -> None:
        with self.lock:
            self.jobs.pop(job.id, None)
            self.journal.drop_job(job.id)
        shutil.rmtree(self.folder / job.id, ignore_errors=True)

    def delete(self, job: Job) -> None:
        with self.lock:
            stop = self.cancelled.get(job.id)
        if stop:
            stop.set()
        self._forget(job)

    def forget_app(self, app_id: str) -> None:
        for job in [job for job in list(self.jobs.values()) if job.app_id == app_id]:
            self.delete(job)

    def sweep(self) -> None:
        """Removes finished jobs with their files after a while."""
        until = time.time() - self.settings.job_keep_seconds
        for job in [job for job in list(self.jobs.values()) if job.status in {"done", "failed"} and job.updated_at < until]:
            self._forget(job)

    def close(self) -> None:
        self.closing = True
        for stop in list(self.cancelled.values()):
            stop.set()
        self.pool.shutdown(wait=False, cancel_futures=True)


__all__ = ["CommandJobs", "Job", "Refused", "openapi", "read_form"]
