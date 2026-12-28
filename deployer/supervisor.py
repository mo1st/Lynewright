"""Start fixed first-party agents for one explicitly approved clean workspace."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import signal
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.request


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


class Supervisor:
    def __init__(self):
        if platform.system() != "Linux" or os.geteuid() == 0:
            raise RuntimeError("Clean-workspace supervisor requires a non-root Linux account.")
        self.api = os.environ.get("LYNEWRIGHT_DEPLOYER_API_URL", "").rstrip("/")
        if not re.fullmatch(r"https://[^/?#]+", self.api):
            raise RuntimeError("Supervisor requires an HTTPS Lynewright API origin.")
        self.token = os.environ.get("LYNEWRIGHT_DEPLOYER_TOKEN", "")
        self.source_worker = os.environ.get("LYNEWRIGHT_SOURCE_WORKER_ID", "")
        self.tenant = os.environ.get("LYNEWRIGHT_SUPERVISOR_TARGET_TENANT_ID", "")
        self.project = os.environ.get("LYNEWRIGHT_SUPERVISOR_TARGET_PROJECT_ID", "")
        if not re.fullmatch(r"dwt_[A-Za-z0-9_-]{32,200}", self.token):
            raise RuntimeError("Parent deployment-worker credential is required.")
        if not re.fullmatch(r"dw_[a-f0-9]{32}", self.source_worker):
            raise RuntimeError("Parent source-worker identity is required.")
        if not re.fullmatch(r"ten_[a-f0-9]{16}", self.tenant) or not re.fullmatch(r"prj_[a-f0-9]{16}", self.project):
            raise RuntimeError("An exact clean-workspace tenant and project are required.")
        self.root = Path(os.environ.get("LYNEWRIGHT_SUPERVISOR_DATA_DIR", ""))
        if not self.root.is_absolute():
            raise RuntimeError("A private absolute supervisor data directory is required.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink() or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise RuntimeError("Supervisor data directory must be owned by this account with mode 0700.")
        self.worker_root = self.root / self.tenant
        self.worker_root.mkdir(mode=0o700, exist_ok=True)
        if self.worker_root.is_symlink() or self.worker_root.stat().st_uid != os.getuid() or self.worker_root.stat().st_mode & 0o077:
            raise RuntimeError("Clean-worker data directory must be private and owned by this account.")
        scope = hashlib.sha256(f"{self.tenant}:{self.project}".encode()).hexdigest()[:12]
        self.agent_root = self.root.parent / f"cw-{scope}"
        self.agent_root.mkdir(mode=0o700, exist_ok=True)
        if self.agent_root.is_symlink() or self.agent_root.stat().st_uid != os.getuid() or self.agent_root.stat().st_mode & 0o077:
            raise RuntimeError("Clean-worker agent directory must be private and owned by this account.")
        deploy_socket = self.agent_root / "d" / ("dep_" + "0" * 32) / "relay/api.sock"
        runtime_root = self.agent_root / "sr"
        if len(os.fsencode(str(deploy_socket))) > 107 or len(os.fsencode(str(runtime_root))) + 60 > 100:
            raise RuntimeError("Supervisor data root is too long for worker Unix sockets; configure it under a shorter private path.")
        self.env_file = self.worker_root / "worker.env"
        self.release = Path(os.environ.get("LYNEWRIGHT_SUPERVISOR_RELEASE_ROOT", ""))
        self.python = Path(os.environ.get("LYNEWRIGHT_SUPERVISOR_PYTHON", str(self.release / "deployer-venv" / "bin" / "python")))
        if not self.release.is_absolute() or not self.python.is_file() or self.release.is_symlink():
            raise RuntimeError("The pinned first-party Lynewright worker release is unavailable.")
        self.claim_id = hashlib.sha256(f"{self.source_worker}:{self.tenant}:{self.project}".encode()).hexdigest()[:48]
        self.units = {
            f"lynewright-clean-{self.tenant}-deployer.service": "deployer.worker",
            f"lynewright-clean-{self.tenant}-source-builder.service": "deployer.source_worker",
            f"lynewright-clean-{self.tenant}-source-runtime.service": "deployer.source_runtime_worker",
        }
        self.unit_dir = Path.home() / ".config/systemd/user"
        self.unit_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.unit_dir.is_symlink() or self.unit_dir.stat().st_uid != os.getuid():
            raise RuntimeError("User systemd unit directory must be owned by this account.")
        self.stopping = False

    def request(self, method: str, path: str, payload: dict | None = None, *, token: str | None = None):
        data = json.dumps(payload, separators=(",", ":")).encode() if payload is not None else None
        request = urllib.request.Request(self.api + path, data=data, method=method, headers={
            "Authorization": "Bearer " + (token or self.token),
            "Content-Type": "application/json", "Accept": "application/json",
        })
        opener = urllib.request.build_opener(NoRedirect())
        try:
            with opener.open(request, timeout=15) as response:
                raw = response.read(1_000_001)
                if len(raw) > 1_000_000:
                    raise RuntimeError("Lynewright supervisor response exceeded its size limit.")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Lynewright supervisor request failed with HTTP {exc.code}.") from None

    def env_values(self, claim: dict) -> dict[str, str]:
        image = str(claim.get("base_image") or "")
        allowed = set(filter(None, os.environ.get("LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES", "").split(",")))
        builder = os.environ.get("LYNEWRIGHT_SOURCE_BUILDER_IMAGE", "")
        runtime = os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_IMAGE", builder)
        if image not in allowed or not re.fullmatch(r".+@sha256:[a-f0-9]{64}", image):
            raise RuntimeError("The approved worker image is outside the local digest-pinned allowlist.")
        if not re.fullmatch(r".+@sha256:[a-f0-9]{64}", builder) or not re.fullmatch(r".+@sha256:[a-f0-9]{64}", runtime):
            raise RuntimeError("Local digest-pinned source toolchain configuration is unavailable.")
        token = str(claim.get("token") or "")
        if not re.fullmatch(r"dwt_[A-Za-z0-9_-]{32,200}", token):
            raise RuntimeError("Lynewright returned an invalid worker credential.")
        worker_id = str(claim.get("worker_id") or "")
        if not re.fullmatch(r"dw_[a-f0-9]{32}", worker_id):
            raise RuntimeError("Lynewright returned an invalid worker identity.")
        data = self.agent_root
        return {
            "LYNEWRIGHT_DEPLOYER_API_URL": self.api,
            "LYNEWRIGHT_DEPLOYER_TOKEN": token,
            "LYNEWRIGHT_DEPLOYER_DATA_DIR": str(data / "d"),
            "LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES": image,
            "LYNEWRIGHT_SOURCE_WORKER_ID": worker_id,
            "LYNEWRIGHT_SOURCE_WORKER_DATA_DIR": str(data / "sb"),
            "LYNEWRIGHT_SOURCE_RUNTIME_DATA_DIR": str(data / "sr"),
            "LYNEWRIGHT_CLEAN_WORKER_ID": worker_id,
            "LYNEWRIGHT_CLEAN_TARGET_TENANT_ID": self.tenant,
            "LYNEWRIGHT_CLEAN_TARGET_PROJECT_ID": self.project,
            "LYNEWRIGHT_SOURCE_BUILDER_IMAGE": builder,
            "LYNEWRIGHT_SOURCE_RUNTIME_IMAGE": runtime,
            "LYNEWRIGHT_SOURCE_MAX_MEMORY_BYTES": os.environ.get("LYNEWRIGHT_SOURCE_MAX_MEMORY_BYTES", "1073741824"),
            "LYNEWRIGHT_SOURCE_MAX_DISK_BYTES": os.environ.get("LYNEWRIGHT_SOURCE_MAX_DISK_BYTES", "2000000000"),
            "LYNEWRIGHT_SOURCE_MAX_RETAINED_BUILDS": os.environ.get("LYNEWRIGHT_SOURCE_MAX_RETAINED_BUILDS", "4"),
            "LYNEWRIGHT_SOURCE_RUNTIME_TOTAL_MEMORY_BYTES": os.environ.get("LYNEWRIGHT_SOURCE_RUNTIME_TOTAL_MEMORY_BYTES", "1073741824"),
            "LYNEWRIGHT_SOURCE_BROKER_ENABLED": os.environ.get("LYNEWRIGHT_SOURCE_BROKER_ENABLED", "1"),
        }

    def write_env(self, values: dict[str, str]) -> None:
        expected = "".join(f"{key}={value}\n" for key, value in sorted(values.items()))
        if self.env_file.exists() or self.env_file.is_symlink():
            self.read_existing_env(values["LYNEWRIGHT_CLEAN_WORKER_ID"])
            current = dict(line.split("=", 1) for line in self.env_file.read_text().splitlines())
            data_paths = {"LYNEWRIGHT_DEPLOYER_DATA_DIR", "LYNEWRIGHT_SOURCE_WORKER_DATA_DIR", "LYNEWRIGHT_SOURCE_RUNTIME_DATA_DIR"}
            if set(current) != set(values) or any(current[key] != value for key, value in values.items() if key not in data_paths):
                raise RuntimeError("Existing clean-worker configuration does not match the approved enrollment.")
            if current != values:
                fd, temporary = tempfile.mkstemp(prefix=".worker.env.", dir=self.worker_root)
                try:
                    with os.fdopen(fd, "w") as output:
                        os.fchmod(output.fileno(), 0o600)
                        output.write(expected)
                        output.flush()
                        os.fsync(output.fileno())
                    os.replace(temporary, self.env_file)
                finally:
                    Path(temporary).unlink(missing_ok=True)
            return
        fd = os.open(self.env_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as output:
            output.write(expected)
            output.flush()
            os.fsync(output.fileno())

    def read_existing_env(self, worker_id: str) -> str:
        info = self.env_file.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Existing clean-worker credential file is not private and owned by this account.")
        values = {}
        for line in self.env_file.read_text().splitlines():
            key, separator, value = line.partition("=")
            if not separator or key in values:
                raise RuntimeError("Existing clean-worker configuration is invalid.")
            values[key] = value
        if values.get("LYNEWRIGHT_CLEAN_WORKER_ID") != worker_id or values.get("LYNEWRIGHT_CLEAN_TARGET_TENANT_ID") != self.tenant or values.get("LYNEWRIGHT_CLEAN_TARGET_PROJECT_ID") != self.project:
            raise RuntimeError("Existing clean-worker configuration is for a different approved scope.")
        token = values.get("LYNEWRIGHT_DEPLOYER_TOKEN", "")
        if not re.fullmatch(r"dwt_[A-Za-z0-9_-]{32,200}", token):
            raise RuntimeError("Existing clean-worker credential is invalid.")
        return token

    def unit_text(self, module: str) -> str:
        if module not in {"deployer.worker", "deployer.source_worker", "deployer.source_runtime_worker"}:
            raise RuntimeError("Supervisor may start only Lynewright first-party workers.")
        limits = "MemoryMax=512M\nCPUQuota=100%\nTasksMax=256\n" if module != "deployer.worker" else "MemoryMax=1G\nCPUQuota=200%\nTasksMax=256\n"
        return ("[Unit]\nDescription=Lynewright clean-workspace first-party worker\nAfter=network-online.target\nWants=network-online.target\n\n"
            "[Service]\nType=simple\nWorkingDirectory=" + str(self.release) + "\nEnvironmentFile=" + str(self.env_file) + "\n"
            "Environment=PYTHONPATH=" + str(self.release / "packages" / "execution-contracts") + "\n"
            "ExecStart=" + str(self.python) + " -m " + module + "\nRestart=on-failure\nRestartSec=10\n"
            "KillMode=process\nTimeoutStopSec=20\nUMask=0077\n" + limits + "LogRateLimitIntervalSec=30s\nLogRateLimitBurst=30\n\n[Install]\nWantedBy=default.target\n")

    def start_agents(self) -> None:
        for name, module in self.units.items():
            path = self.unit_dir / name
            expected = self.unit_text(module)
            if path.is_symlink() or (path.exists() and (not stat.S_ISREG(path.stat().st_mode) or path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077 or path.read_text() != expected)):
                raise RuntimeError("A clean-worker unit already exists with different contents.")
            if not path.exists():
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                with os.fdopen(fd, "w") as output:
                    output.write(expected)
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        subprocess.run(["systemctl", "--user", "enable", "--now", *self.units], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for unit in self.units:
            subprocess.run(["systemctl", "--user", "is-active", "--quiet", unit], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def once(self) -> None:
        request = {"source_worker_id":self.source_worker,"target_tenant_id":self.tenant,
                   "target_project_id":self.project,"claim_id":self.claim_id}
        claim = self.request("POST", "/api/deployer/v1/supervisor/bootstrap/claim", request)
        if claim.get("status") == "claimed":
            if claim.get("target_tenant_id") != self.tenant or claim.get("target_project_id") != self.project or claim.get("claim_id") != self.claim_id:
                raise RuntimeError("Lynewright returned a bootstrap for a different approved scope.")
            self.write_env(self.env_values(claim))
        elif claim.get("status") != "consumed":
            raise RuntimeError("Lynewright returned an unknown bootstrap state.")
        elif not re.fullmatch(r"dw_[a-f0-9]{32}", str(claim.get("worker_id") or "")):
            raise RuntimeError("Lynewright returned an invalid consumed worker identity.")
        self.start_agents()
        target_token = str(claim.get("token") or self.read_existing_env(str(claim["worker_id"])))
        for _ in range(60):
            readiness = self.request("GET", "/api/deployer/v1/readiness", token=target_token)
            if readiness.get("id") == claim.get("worker_id") and readiness.get("enabled") and readiness.get("source_build_ready") and readiness.get("private_mcp_ready"):
                if claim.get("status") == "claimed":
                    self.request("POST", "/api/deployer/v1/supervisor/bootstrap/acknowledge", request)
                return
            time.sleep(2)
        raise RuntimeError("Clean-workspace worker agents did not report full build and runtime readiness.")

    def run(self):
        while not self.stopping:
            try:
                self.once()
                if self.stopping: break
                time.sleep(60)
            except Exception:
                print("Clean-workspace supervisor is waiting for an approved enrollment or worker readiness.", flush=True)
                for _ in range(30):
                    if self.stopping: break
                    time.sleep(1)


def main():
    supervisor = Supervisor()
    signal.signal(signal.SIGTERM, lambda *_: setattr(supervisor, "stopping", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(supervisor, "stopping", True))
    supervisor.run()


if __name__ == "__main__":
    main()
