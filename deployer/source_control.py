"""Bounded enrolled-worker control client; no repository code runs here."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request

from .bridge import NoRedirect
from .container_runtime import batch_flags, probe_batch_flags


class SourceCommandError(RuntimeError):
    def __init__(self, message: str, returncode: int | None = None, output_preview: bytes = b''):
        super().__init__(message)
        self.returncode = returncode
        self.output_preview = output_preview


class SourceCommandTimeout(RuntimeError):
    """A command stopped at its time or output limit (or by a stop request); nothing was learned."""


# Podman could not answer: a timeout, or any non-zero exit the caller did not expect.
COMMAND_UNAVAILABLE = (SourceCommandError, SourceCommandTimeout)


class SourceControl:
    def __init__(self):
        self.api = os.environ.get("LYNEWRIGHT_DEPLOYER_API_URL", "").rstrip("/")
        parts = urllib.parse.urlsplit(self.api)
        if parts.scheme != "https" or not parts.netloc or parts.username or parts.password or parts.path not in {"", "/"} or parts.query or parts.fragment:
            raise RuntimeError("Source worker requires a configured HTTPS API origin.")
        self.token = os.environ.get("LYNEWRIGHT_DEPLOYER_TOKEN", "")
        if len(self.token) < 32:
            raise RuntimeError("Enrolled worker authentication is required.")
        self.stopping = False

    def request(self, path: str, payload: dict | None = None, *, timeout: float = 30) -> dict:
        request = urllib.request.Request(self.api + path, data=json.dumps(payload or {}).encode(),
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}, method="POST")
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
        with opener.open(request, timeout=timeout) as response:
            body = response.read(3_000_001)
            if len(body) > 3_000_000:
                raise RuntimeError("Source worker control response exceeds its limit.")
        return json.loads(body)

    def verify_batch_flags(self, image: str) -> None:
        """Try the configured priority flags once on a throwaway container of a preloaded image."""
        self.batch_flags_usable = probe_batch_flags(lambda flags, memory: self.command([
            "podman", "run", "--rm", "--pull=never", "--network=none", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--memory=" + str(memory), "--pids-limit=16", "--user=10001:10001",
            *flags, "--entrypoint=python", image, "-I", "-c", "pass"]))

    def batch_flags(self, memory_bytes: int | None = None) -> list[str]:
        """Priority flags for a new container; empty until this host proved it can apply them."""
        return batch_flags(memory_bytes) if getattr(self, "batch_flags_usable", False) else []

    def download(self, path: str, destination: Path, *, lease_id: str, expected_bytes: int,
                 expected_sha256: str, check=lambda: None):
        request = urllib.request.Request(self.api + path, headers={"Authorization": "Bearer " + self.token,
                                                                  "X-Source-Lease": lease_id})
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
        total = 0
        digest = hashlib.sha256()
        try:
            with opener.open(request, timeout=30) as response, destination.open("xb") as output:
                while chunk := response.read(1024 * 1024):
                    check()
                    total += len(chunk)
                    if total > expected_bytes:
                        raise RuntimeError("Approved build transfer exceeded its size.")
                    digest.update(chunk)
                    output.write(chunk)
            if total != expected_bytes or digest.hexdigest() != expected_sha256:
                raise RuntimeError("Build transfer differs from approved bytes.")
        except BaseException:
            destination.unlink(missing_ok=True)
            raise

    def command(self, arguments: list[str], *, timeout: float = 30, max_output: int = 1_000_000,
                output_path: Path | None = None, input_bytes: bytes = b"", check=lambda: None, merge_output: bool = False) -> bytes:
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("LYNEWRIGHT_") and key not in {"NODE_OPTIONS", "NODE_PATH", "PYTHONPATH", "PYTHONHOME"}}
        environment["PATH"] = "/usr/local/bin:/usr/bin:/bin"
        with tempfile.TemporaryFile() as temporary, tempfile.TemporaryFile() as incoming, tempfile.TemporaryFile() as errors:
            if len(input_bytes) > 70_000:
                raise RuntimeError("Source command input exceeds its control bound.")
            incoming.write(input_bytes); incoming.seek(0)
            output = output_path.open("xb+") if output_path else temporary
            try:
                process = subprocess.Popen(arguments, stdin=incoming, stdout=output, stderr=output if merge_output else errors,
                                           env=environment, start_new_session=True)
                deadline = time.monotonic() + timeout
                next_check = 0
                try:
                    while process.poll() is None:
                        now = time.monotonic()
                        if self.stopping or now > deadline or os.fstat(output.fileno()).st_size + os.fstat(errors.fileno()).st_size > max_output:
                            raise SourceCommandTimeout("Source worker command exceeded its control bounds.")
                        if now >= next_check:
                            check()
                            next_check = now + 5
                        time.sleep(0.1)
                except BaseException:
                    try: os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                    process.wait()
                    raise
                if process.returncode or os.fstat(output.fileno()).st_size + os.fstat(errors.fileno()).st_size > max_output:
                    output.seek(0); errors.seek(0)
                    raise SourceCommandError("Source worker command failed or exceeded its output bound.", process.returncode,
                                             errors.read(4096) + output.read(4096))
                if output_path:
                    return b""
                output.seek(0)
                return output.read(max_output + 1)
            finally:
                if output_path:
                    output.close()
