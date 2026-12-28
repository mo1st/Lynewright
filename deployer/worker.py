"""Single Linux rootless worker with a durable journal and deterministic resources."""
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
import stat
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

from execution_contracts import DeploymentIntent, canonical_json
from execution_contracts.deployment_recipe import CONTAINERFILE, VERIFY_WHEEL
from .bridge import NoRedirect, RunnerBridge
from .container_runtime import batch_flags, probe_batch_flags
from . import pacing


class DeploymentStopped(RuntimeError): pass


class PodmanUnavailable(RuntimeError):
    """A Podman command timed out or failed: the host could not be checked, nothing was learned.

    ``returncode`` is None for a command stopped at its time or output limit.
    """
    def __init__(self, message, returncode=None):
        super().__init__(message)
        self.returncode = returncode


class ContainerIdentityMismatch(RuntimeError):
    """The container that answered carries another deployment's labels or intent."""


def check_attention_code():
    """Code sent with that report. The API keeps a lease recoverable only for runtime_start_failed."""
    value = os.environ.get("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_CODE", "").strip()
    return value if re.fullmatch(r"[a-z][a-z0-9_]{0,79}", value) else "runtime_start_failed"


class Worker:
    recovery_max_attempts = 3

    def __init__(self):
        if platform.system() != "Linux" or os.geteuid() == 0:
            raise RuntimeError("Deployment worker requires a non-root Linux account.")
        raw = os.environ.get("LYNEWRIGHT_DEPLOYER_DATA_DIR", "")
        self.root = Path(raw)
        if not raw or not self.root.is_absolute() or any(x in raw for x in (",", ":", '"', "\n", "\r")):
            raise RuntimeError("A private absolute worker directory is required.")
        if len(os.fsencode(str(self.root / ("dep_"+"0"*32) / "relay/api.sock"))) > 107:
            raise RuntimeError("Worker directory is too long for Linux Unix sockets; use a short private runtime path.")
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.is_symlink() or self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise RuntimeError("Worker directory must be owned by this account with mode 0700.")
        self.api = os.environ.get("LYNEWRIGHT_DEPLOYER_API_URL", "").rstrip("/")
        parsed = urllib.parse.urlsplit(self.api)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise RuntimeError("Worker requires an operator-configured HTTPS API origin.")
        self.token = os.environ.get("LYNEWRIGHT_DEPLOYER_TOKEN", "")
        if len(self.token) < 32: raise RuntimeError("Enrolled worker token is required.")
        self.allowed = set(filter(None, os.environ.get("LYNEWRIGHT_DEPLOYER_ALLOWED_IMAGES", "").split(",")))
        if not self.allowed: raise RuntimeError("Preloaded digest-pinned runner images must be approved locally.")
        self.max_memory = int(os.environ.get("LYNEWRIGHT_DEPLOYER_MAX_MEMORY_BYTES", "1073741824"))
        self.max_cpu = int(os.environ.get("LYNEWRIGHT_DEPLOYER_MAX_CPU_MILLIS", "2000"))
        self.max_pids = int(os.environ.get("LYNEWRIGHT_DEPLOYER_MAX_PIDS", "256"))
        self.max_runtimes = int(os.environ.get("LYNEWRIGHT_DEPLOYER_MAX_RUNTIMES", "4"))
        self.max_total_memory = int(os.environ.get("LYNEWRIGHT_DEPLOYER_MAX_TOTAL_MEMORY_BYTES", "2147483648"))
        self.min_free = int(os.environ.get("LYNEWRIGHT_DEPLOYER_MIN_FREE_BYTES", "2147483648"))
        if min(self.max_memory, self.max_cpu, self.max_pids, self.max_runtimes, self.max_total_memory, self.min_free) <= 0:
            raise RuntimeError("Worker budgets must be positive.")
        import fcntl
        fd = os.open(self.root / "worker.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        self.lock = os.fdopen(fd, "r+b")
        if os.fstat(fd).st_nlink != 1: raise RuntimeError("Worker lock cannot be shared by hard links.")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.db = sqlite3.connect(self.root / "deployments.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS deployments (
            id TEXT PRIMARY KEY, intent_json TEXT NOT NULL, intent_hash TEXT NOT NULL,
            phase TEXT NOT NULL, image_id TEXT, deadline REAL NOT NULL)""")
        deployment_columns = {column[1] for column in self.db.execute("PRAGMA table_info(deployments)")}
        for name, declaration in (("recovery_attempts", "INTEGER NOT NULL DEFAULT 0"),
                                  ("recovery_next", "REAL NOT NULL DEFAULT 0"),
                                  ("recovery_error", "TEXT NOT NULL DEFAULT ''"),
                                  ("recovery_held", "INTEGER NOT NULL DEFAULT 0")):
            if name not in deployment_columns:
                self.db.execute(f"ALTER TABLE deployments ADD COLUMN {name} {declaration}")
        self.db.commit()
        self.bridges = {}
        self.stopping = False
        info = json.loads(self.podman(["info", "--format=json"]))
        if not info.get("host", {}).get("security", {}).get("rootless") or info.get("host", {}).get("cgroupVersion") != "v2":
            raise RuntimeError("Rootless Podman with cgroup v2 is required.")
        self.verify_batch_flags()

    def verify_batch_flags(self):
        """Try the configured priority flags once on a throwaway container of an approved, preloaded image."""
        image = next((item for item in sorted(self.allowed) if self.image(item) is not None), None)
        self.batch_flags_usable = image is not None and probe_batch_flags(lambda flags, memory: self.podman([
            "run", "--rm", "--pull=never", "--network=none", "--read-only", "--user=10001:10001", "--cap-drop=all",
            "--security-opt=no-new-privileges", f"--memory={memory}", "--pids-limit=16", *flags,
            "--entrypoint=python", image, "-I", "-c", "pass"], silent=True))

    def batch_flags(self, memory_bytes=None):
        """Priority flags for a new container; empty until this host proved it can apply them."""
        return batch_flags(memory_bytes) if getattr(self, "batch_flags_usable", False) else []

    def podman(self, args, *, timeout=30, optional=False, silent=False):
        # Neither API enrollment credentials nor task credentials are inherited
        # by build commands. No shell and no caller-provided command arguments.
        env = {key: value for key,value in os.environ.items() if not key.startswith("LYNEWRIGHT_")}
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(["podman", *args], stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL if silent else output, stderr=subprocess.DEVNULL,
                env=env, start_new_session=True)
            deadline = time.monotonic()+timeout
            try:
                while process.poll() is None:
                    if time.monotonic()>deadline or (not silent and output.tell()>1_000_000):
                        raise PodmanUnavailable("Podman command exceeded its control limit.")
                    time.sleep(0.1)
            except BaseException:
                os.killpg(process.pid, signal.SIGKILL); process.wait()
                raise
            if process.returncode and not optional:
                raise PodmanUnavailable("Podman operation failed; inspect owned resources.", process.returncode)
            if process.returncode: return None
            output.seek(0)
            return output.read(1_000_001).decode("utf-8") if not silent else ""

    def api_request(self, method, path, payload=None, *, timeout=40):
        req = urllib.request.Request(self.api+path, data=json.dumps(payload).encode() if payload is not None else None,
            method=method, headers={"Authorization":"Bearer "+self.token, "Content-Type":"application/json"})
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as response:
            body=response.read(1_000_001)
            if len(body)>1_000_000: raise RuntimeError("Deployment API response exceeds its bound.")
            return json.loads(body)

    def checkpoint(self, deployment_id, phase, image_id=None):
        held = 1 if phase == "running" else 0 if phase in {"needs_attention", "replaced", "stopped"} else None
        self.db.execute("UPDATE deployments SET phase=?,image_id=COALESCE(?,image_id),recovery_held=COALESCE(?,recovery_held) WHERE id=?",
                        (phase,image_id,held,deployment_id))
        self.db.commit()
        self._steady().pop(deployment_id, None)  # A changed phase is looked at on the next pass.

    @staticmethod
    def name(intent): return "lw-deploy-"+intent.deployment_id.removeprefix("dep_")

    def inspect_container(self, intent, digest):
        """The owned container, None when Podman says it does not exist.

        Raises PodmanUnavailable when Podman could not answer (time limit, any
        error), and ContainerIdentityMismatch only for a container that answered
        with another owner or intent.
        """
        try:
            self.podman(["container", "exists", self.name(intent)])
        except PodmanUnavailable as exc:
            if exc.returncode == 1: return None  # 1 = no such container; 125 and others are errors.
            raise
        raw=self.podman(["container", "inspect", "--format=json", self.name(intent)])
        if raw is None: return None
        value=json.loads(raw)[0]
        labels=value.get("Config",{}).get("Labels") or {}
        if labels.get("lynewright.deployment.id") != intent.deployment_id or labels.get("lynewright.deployment.intent") != digest:
            raise ContainerIdentityMismatch("Container ownership or approved intent does not match.")
        return value

    def ensure_bridge(self, intent, token=None):
        if intent.deployment_id in self.bridges: return
        directory=self.root/intent.deployment_id
        socket_dir=directory/"relay"
        env_file=directory/"runner.env"
        if token is not None and not env_file.exists():
            directory.mkdir(mode=0o700, exist_ok=True)
            fd=os.open(env_file,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,"w") as out:
                out.write("LYNEWRIGHT_RUNNER_TOKEN="+token+"\n")
                out.write("LYNEWRIGHT_RUNNER_API_URL=http+unix:///run/lynewright/api.sock\n")
                out.write("LYNEWRIGHT_RUNNER_INTEGRATION_ID="+intent.integration_id+"\n")
                out.write("LYNEWRIGHT_RUNNER_MANIFEST="+intent.manifest_module+"\n")
                out.write("LYNEWRIGHT_RUNNER_DEPLOYMENT_ID="+intent.deployment_id+"\n")
                out.flush(); os.fsync(out.fileno())
        if env_file.is_symlink() or env_file.stat().st_nlink != 1 or env_file.stat().st_mode & 0o077:
            raise RuntimeError("Runner environment file is not private.")
        stored=env_file.read_text().splitlines()[0].partition("=")[2]
        if token is not None and not secrets_equal(stored,token):
            raise RuntimeError("Runner token changed for an existing deployment.")
        socket_dir.mkdir(mode=0o711,exist_ok=True)
        if socket_dir.is_symlink(): raise RuntimeError("Relay directory cannot be a symbolic link.")
        # A service commonly runs with umask 0077. The container's mapped UID
        # still needs directory search permission on this one mounted directory.
        socket_dir.chmod(0o711)
        # Mount the stable directory, rather than a socket inode. Rebinding the
        # socket after controller restart must be visible to the same runtime.
        self.bridges[intent.deployment_id]=RunnerBridge(socket_dir/"api.sock",api_url=self.api,runner_token=stored,
            local_origin=os.getenv("LYNEWRIGHT_DEPLOYER_LOCAL_ORIGIN", "").strip()=="1")

    def image(self, reference, *, digest=None):
        raw=self.podman(["image","inspect","--format=json",reference],optional=True)
        if raw is None: return None
        value=json.loads(raw)[0]
        if digest is not None and (value.get("Labels") or {}).get("lynewright.deployment.intent") != digest:
            raise RuntimeError("Built image approval label changed.")
        image_id=value["Id"]
        return image_id if image_id.startswith("sha256:") else "sha256:"+image_id

    def download_wheel(self, intent, directory):
        req=urllib.request.Request(self.api+f"/api/deployer/v1/deployments/{intent.deployment_id}/wheel",headers={"Authorization":"Bearer "+self.token})
        path=directory/intent.wheel_filename
        hasher=hashlib.sha256(); total=0
        opener=urllib.request.build_opener(NoRedirect(),urllib.request.ProxyHandler({}))
        with opener.open(req,timeout=30) as response, path.open("xb") as out:
            while chunk:=response.read(1024*1024):
                total+=len(chunk)
                if total>intent.wheel_bytes: raise RuntimeError("Wheel download exceeded approved length.")
                hasher.update(chunk); out.write(chunk)
            out.flush(); os.fsync(out.fileno())
        if total!=intent.wheel_bytes or hasher.hexdigest()!=intent.wheel_sha256:
            raise RuntimeError("Wheel download does not match approved bytes.")
        with zipfile.ZipFile(path) as archive:
            entries=archive.infolist()
            if len(entries)>2000: raise RuntimeError("Wheel has too many files.")
            expanded=0
            for item in entries:
                parts=item.filename.split("/")
                if item.filename.startswith("/") or ".." in parts or "\\" in item.filename or stat.S_ISLNK(item.external_attr>>16):
                    raise RuntimeError("Wheel path is unsafe.")
                if item.is_dir(): continue
                with archive.open(item) as source:
                    while chunk:=source.read(1024*1024):
                        expanded+=len(chunk)
                        if expanded>128*1024*1024: raise RuntimeError("Wheel expansion budget exceeded.")
        return path

    def retire_replaced_runtime(self, intent, *, dispatch_until):
        if not intent.replaces_deployment_id:
            return
        if time.time()>dispatch_until:
            raise RuntimeError("Replacement start authorization expired.")
        previous=self.db.execute("SELECT * FROM deployments WHERE id=?",(intent.replaces_deployment_id,)).fetchone()
        if previous is None:
            return  # Admission can fail before journaling, leaving no runtime to retire.
        # A deployment whose runner credential was revoked is retired by the
        # monitor to "stopped"; that is exactly the case replacement exists
        # for, so it is a valid retained checkpoint too. The exact intent
        # equality below still binds the replacement to the same inputs.
        if previous["phase"] not in {"needs_attention","replaced","stopped"}:
            raise RuntimeError("Replacement requires the retained failed deployment checkpoint.")
        old=DeploymentIntent.model_validate_json(previous["intent_json"])
        expected=old.model_dump(mode="json")
        expected.update(deployment_id=intent.deployment_id,replaces_deployment_id=old.deployment_id)
        if intent.model_dump(mode="json")!=expected:
            raise RuntimeError("Replacement changed the approved runtime inputs.")
        container=self.inspect_container(old,previous["intent_hash"])
        if container is not None:
            if str(container["Image"]).removeprefix("sha256:")!=str(previous["image_id"]).removeprefix("sha256:"):
                raise RuntimeError("Previous runtime image identity changed; manual inspection required.")
            self.podman(["stop","--time=10",self.name(old)])
            self.podman(["rm",self.name(old)])
        bridge=self.bridges.pop(old.deployment_id,None)
        if bridge is not None:
            bridge.close()
        self.checkpoint(old.deployment_id,"replaced")

    def deploy(self, envelope):
        intent=DeploymentIntent.model_validate(envelope["intent"])
        digest=hashlib.sha256(canonical_json(intent).encode()).hexdigest()
        if digest != envelope["intent_hash"]: raise RuntimeError("Deployment envelope hash is invalid.")
        if intent.image not in self.allowed or intent.cpu_millis>self.max_cpu or intent.memory_bytes>self.max_memory or intent.pids>self.max_pids:
            raise RuntimeError("Deployment exceeds this worker's approved image/resource policy.")
        row=self.db.execute("SELECT * FROM deployments WHERE id=?",(intent.deployment_id,)).fetchone()
        if row is None:
            self.retire_replaced_runtime(intent,dispatch_until=envelope["dispatch_until"])
            # Failed/uncertain deployments retain reservations until operator
            # reconciliation; they may still own a build or runtime resource.
            rows=list(self.db.execute("SELECT intent_json FROM deployments WHERE phase IN ('received','building','image_ready','creating','starting','running') OR (phase='needs_attention' AND recovery_held=1)"))
            if len(rows)>=self.max_runtimes or sum(DeploymentIntent.model_validate_json(r[0]).memory_bytes for r in rows)+intent.memory_bytes>self.max_total_memory:
                raise RuntimeError("Worker runtime reservations are full.")
            if shutil.disk_usage(self.root).free < self.min_free: raise RuntimeError("Worker requires more free storage.")
            if self.image(intent.image) is None: raise RuntimeError("Approved digest-pinned base/image is not preloaded on this worker.")
            self.db.execute("INSERT INTO deployments(id,intent_json,intent_hash,phase,image_id,deadline) VALUES (?,?,?,'received',NULL,?)",(intent.deployment_id,canonical_json(intent),digest,envelope["dispatch_until"]))
            self.db.commit(); row=self.db.execute("SELECT * FROM deployments WHERE id=?",(intent.deployment_id,)).fetchone()
        if row["intent_hash"]!=digest or row["phase"]=="needs_attention": raise RuntimeError("Deployment cannot be replayed or changed.")
        self.ensure_bridge(intent,envelope["runner_token"])
        tag="localhost/lynewright-deployment:"+intent.deployment_id
        image_id=row["image_id"]
        phase=row["phase"]
        if phase in {"received","building"}:
            if time.time()>row["deadline"]: raise RuntimeError("Deployment dispatch deadline expired.")
            image_id=self.image(tag,digest=digest) if intent.kind=="package" else self.image(intent.image)
            if image_id is None:
                if phase=="building": raise RuntimeError("Interrupted build has no verified output; inspect it without replay.")
                self.checkpoint(intent.deployment_id,"building")
                with tempfile.TemporaryDirectory(prefix="build-",dir=self.root) as tmp:
                    directory=Path(tmp)
                    self.download_wheel(intent,directory)
                    (directory/"Containerfile").write_text(CONTAINERFILE.replace("%BASE_IMAGE%",intent.image).replace("%WHEEL_FILENAME%",intent.wheel_filename))
                    (directory/"verify_wheel.py").write_text(VERIFY_WHEEL)
                    self.podman(["build","--network=none","--pull=never","--no-cache","--layers=false","--cap-drop=all",
                        "--security-opt=no-new-privileges",f"--memory={intent.memory_bytes}","--cpu-period=100000",f"--cpu-quota={intent.cpu_millis*100}",
                        f"--ulimit=nproc={intent.pids}:{intent.pids}","--ulimit=nofile=1024:1024","--label","lynewright.deployment.intent="+digest,
                        "--tag",tag,str(directory)],timeout=min(300,max(1,int(row["deadline"]-time.time()))),silent=True)
                image_id=self.image(tag,digest=digest)
                if image_id is None: raise RuntimeError("Build did not produce an approved output image.")
            self.checkpoint(intent.deployment_id,"image_ready",image_id); phase="image_ready"
        container=self.inspect_container(intent,digest)
        if container is None:
            if phase not in {"image_ready","creating"} or time.time()>row["deadline"]:
                raise RuntimeError("A previously started runtime is missing; it will not be recreated automatically.")
            self.checkpoint(intent.deployment_id,"creating")
            self.podman(["create","--name",self.name(intent),"--pull=never","--network=none","--read-only","--user=10001:10001",
                "--cap-drop=all","--security-opt=no-new-privileges",f"--memory={intent.memory_bytes}",f"--cpus={intent.cpu_millis/1000:.3f}",
                *self.batch_flags(intent.memory_bytes),
                f"--pids-limit={intent.pids}",f"--tmpfs=/tmp:rw,nosuid,nodev,size={intent.tmp_bytes},mode=1777","--log-driver=none","--restart=no",
                "--label","lynewright.deployment.id="+intent.deployment_id,"--label","lynewright.deployment.intent="+digest,
                "--mount","type=bind,source="+str(self.root/intent.deployment_id/"relay")+",destination=/run/lynewright,ro=true",
                "--env-file",str(self.root/intent.deployment_id/"runner.env"),"--entrypoint=python",image_id,"/opt/lynewright/runner.py"])
            container=self.inspect_container(intent,digest)
        if container is None or str(container["Image"]).removeprefix("sha256:") != str(image_id).removeprefix("sha256:"):
            raise RuntimeError("Runtime image identity does not match its checkpoint.")
        if container["State"]["Status"]=="created":
            if time.time()>row["deadline"]: raise RuntimeError("Runtime start authorization expired.")
            self.checkpoint(intent.deployment_id,"starting",image_id)
            self.podman(["start",self.name(intent)])
        elif container["State"]["Status"]!="running":
            raise RuntimeError("Runtime exited; automatic restart could repeat startup effects.")
        self.checkpoint(intent.deployment_id,"running",image_id)
        self.api_request("POST",f"/api/deployer/v1/deployments/{intent.deployment_id}/observe",{"image_id":image_id})

    def recovery_attention(self, row, intent, code, *, held=False, attempts=None, retry_at=0, recoverable=False):
        attempts = row["recovery_attempts"] if attempts is None and "recovery_attempts" in row.keys() else attempts or 0
        held = held or recoverable
        self.db.execute("UPDATE deployments SET phase='needs_attention',recovery_attempts=?,recovery_next=?,recovery_error=?,recovery_held=? WHERE id=?",
                        (attempts,retry_at,code,int(held),intent.deployment_id))
        self.db.commit()
        self.api_request("POST",f"/api/deployer/v1/deployments/{intent.deployment_id}/observe",
                         {"error_code":code,"recoverable":recoverable})
        # The same finding as last time, with no retry pending, was reported again:
        # look at it once per steady interval instead of on every pass.
        if (not retry_at and row["phase"] == "needs_attention" and "recovery_error" in row.keys()
                and row["recovery_error"] == code):
            self._steady()[intent.deployment_id] = (time.monotonic() + pacing.steady_check_seconds(), "needs_attention")

    def remove_terminal(self, row, intent):
        container = self.inspect_container(intent, row["intent_hash"])
        if container is not None:
            image = str(container.get("Image") or "").removeprefix("sha256:")
            expected = str(row["image_id"] or "").removeprefix("sha256:")
            container_id = container.get("Id")
            if not expected or image != expected or not isinstance(container_id, str) or not re.fullmatch(r"[a-f0-9]{64}", container_id):
                self.recovery_attention(row,intent,"container_image_mismatch")
                return
            self.podman(["rm","--force",container_id])
        bridge = self.bridges.pop(intent.deployment_id,None)
        if bridge is not None: bridge.close()
        self.db.execute("UPDATE deployments SET phase='stopped',recovery_held=0,recovery_error='',recovery_next=0 WHERE id=?",(intent.deployment_id,))
        self.db.commit()

    def _steady(self):
        return self.__dict__.setdefault("_steady_deployments", {})

    def _unchecked(self):
        return self.__dict__.setdefault("_unchecked_deployments", {})

    def check_succeeded(self, deployment_id):
        self._unchecked().pop(deployment_id, None)

    def check_unavailable(self, row, intent, error):
        """Podman could not answer: nothing about the container was learned.

        Phase, container and relay stay as they are and the next pass checks
        again. Only checks that keep failing for the configured count or time
        are reported, as recoverable attention that keeps the runner credential;
        the next good check reports running again.
        """
        now = time.monotonic()
        first, failures, reported = self._unchecked().get(intent.deployment_id, (now, 0, False))
        failures += 1
        print(f"Deployment {intent.deployment_id}: container check could not run ({error}); "
              f"left unchanged, checking again next pass (failure {failures}).", flush=True)
        if row["phase"] == "running":
            try: self.ensure_bridge(intent)  # A restarted worker keeps serving the relay meanwhile.
            except Exception: pass
        limit_failures, limit_seconds = pacing.check_attention_failures(), pacing.check_attention_seconds()
        due = (limit_failures and failures >= limit_failures) or (limit_seconds and now - first >= limit_seconds)
        if due and not reported:
            self.api_request("POST",f"/api/deployer/v1/deployments/{intent.deployment_id}/observe",
                             {"error_code":check_attention_code(),"recoverable":True})
            reported = True
        self._unchecked()[intent.deployment_id] = (first, failures, reported)

    def monitor_due_in(self):
        """Seconds until monitor() has something to look at; None when nothing is deployed.

        A deployment last verified as running, or whose reported finding did not
        change, is re-verified once per steady interval. Any other deployment is
        looked at on every pass, as before.
        """
        ids = [row[0] for row in self.db.execute("SELECT id FROM deployments WHERE phase NOT IN ('replaced','stopped','removed')")]
        if not ids:
            return None
        steady, now = self._steady(), time.monotonic()
        return max(0.0, min(steady.get(item, (now, ""))[0] for item in ids) - now)

    def monitor(self):
        rows = list(self.db.execute("SELECT * FROM deployments WHERE phase NOT IN ('replaced','stopped','removed')"))
        steady = self._steady()
        for row in rows:
            # Verified and reported a moment ago and untouched since: nothing to re-check yet.
            until, phase = steady.get(row["id"], (0, ""))
            if row["phase"] == phase and time.monotonic() < until:
                continue
            steady.pop(row["id"], None)
            intent = DeploymentIntent.model_validate_json(row["intent_json"])
            digest = hashlib.sha256(canonical_json(intent).encode()).hexdigest()
            if digest != row["intent_hash"] or intent.deployment_id != row["id"]:
                self.recovery_attention(row,intent,"approved_intent_changed")
                continue
            if (intent.image not in self.allowed or intent.cpu_millis > self.max_cpu
                    or intent.memory_bytes > self.max_memory or intent.pids > self.max_pids):
                self.recovery_attention(row,intent,"worker_policy_changed")
                continue
            try:
                lease = self.api_request("GET",f"/api/deployer/v1/deployments/{intent.deployment_id}/lease")
            except urllib.error.HTTPError as exc:
                if exc.code in {401,403,404}:
                    try: self.remove_terminal(row,intent)
                    except PodmanUnavailable as error: self.check_unavailable(row,intent,error)
                    except RuntimeError: self.recovery_attention(row,intent,"container_identity_mismatch")
                    continue
                raise
            if not lease.get("active"):
                if lease.get("terminal"):
                    try: self.remove_terminal(row,intent)
                    except PodmanUnavailable as error: self.check_unavailable(row,intent,error)
                    except RuntimeError: self.recovery_attention(row,intent,"container_identity_mismatch")
                else:
                    self.recovery_attention(row,intent,lease.get("reason") or "lease_inactive")
                continue
            if lease.get("intent_hash") != digest or (lease.get("image_id") and row["image_id"] != lease["image_id"]):
                self.recovery_attention(row,intent,"approved_intent_changed")
                continue
            try:
                container = self.inspect_container(intent,digest)
            except PodmanUnavailable as error:
                self.check_unavailable(row,intent,error)
                continue
            except RuntimeError:
                self.recovery_attention(row,intent,"container_identity_mismatch")
                continue
            self.check_succeeded(intent.deployment_id)
            if container is None:
                self.recovery_attention(row,intent,"container_missing")
                continue
            image = str(container.get("Image") or "").removeprefix("sha256:")
            expected = str(row["image_id"] or "").removeprefix("sha256:")
            if not expected or image != expected:
                self.recovery_attention(row,intent,"container_image_mismatch")
                continue
            status = container.get("State",{}).get("Status")
            if status == "paused":
                self.recovery_attention(row,intent,"runtime_paused",held=True)
                continue
            if status == "running":
                # A worker that restarted while the container kept running has to
                # serve that runtime's relay socket again, or its runner stays cut off.
                try:
                    self.ensure_bridge(intent)
                except Exception:
                    self.recovery_attention(row,intent,"runner_configuration_unavailable")
                    continue
                self.db.execute("UPDATE deployments SET phase='running',recovery_held=1,recovery_attempts=0,recovery_next=0,recovery_error='' WHERE id=?",(intent.deployment_id,))
                self.db.commit()
                self.api_request("POST",f"/api/deployer/v1/deployments/{intent.deployment_id}/observe",{"image_id":row["image_id"]})
                # Lease, intent, container identity and state were all just verified and reported.
                steady[row["id"]] = (time.monotonic() + pacing.steady_check_seconds(), "running")
                continue
            now = time.time()
            attempts = row["recovery_attempts"]
            if attempts >= self.recovery_max_attempts:
                self.recovery_attention(row,intent,"recovery_attempts_exhausted",attempts=attempts)
                continue
            if now < row["recovery_next"]:
                if row["phase"] != "needs_attention" or not row["recovery_held"]:
                    self.recovery_attention(row,intent,"runtime_start_failed",held=True,attempts=attempts,
                                            retry_at=row["recovery_next"],recoverable=True)
                continue
            other_rows = list(self.db.execute("SELECT intent_json FROM deployments WHERE id<>? AND (phase IN ('received','building','image_ready','creating','starting','running') OR (phase='needs_attention' AND recovery_held=1))",
                                              (intent.deployment_id,)))
            if (len(other_rows) >= self.max_runtimes or
                    sum(DeploymentIntent.model_validate_json(item[0]).memory_bytes for item in other_rows) + intent.memory_bytes > self.max_total_memory):
                self.recovery_attention(row,intent,"worker_capacity_exhausted")
                continue
            attempts += 1
            retry_at = now + (2 ** attempts)
            try:
                self.ensure_bridge(intent)
            except Exception:
                self.recovery_attention(row,intent,"runner_configuration_unavailable")
                continue
            lease = self.api_request("GET",f"/api/deployer/v1/deployments/{intent.deployment_id}/lease")
            if not lease.get("active"):
                if lease.get("terminal"):
                    self.remove_terminal(row,intent)
                else:
                    self.recovery_attention(row,intent,lease.get("reason") or "lease_inactive")
                continue
            if lease.get("intent_hash") != digest or (lease.get("image_id") and lease["image_id"] != row["image_id"]):
                self.recovery_attention(row,intent,"approved_intent_changed")
                continue
            try:
                current = self.inspect_container(intent,digest)
            except PodmanUnavailable as error:
                self.check_unavailable(row,intent,error)
                continue
            except RuntimeError:
                self.recovery_attention(row,intent,"container_identity_mismatch")
                continue
            container_id = current.get("Id") if current else None
            if (container_id != container.get("Id") or not isinstance(container_id,str)
                    or not re.fullmatch(r"[a-f0-9]{64}",container_id)
                    or str(current.get("Image") or "").removeprefix("sha256:") != expected):
                self.recovery_attention(row,intent,"container_identity_mismatch")
                continue
            self.recovery_attention(row,intent,"runtime_start_failed",held=True,attempts=attempts,
                                    retry_at=retry_at,recoverable=True)
            lease = self.api_request("GET",f"/api/deployer/v1/deployments/{intent.deployment_id}/lease")
            if not lease.get("active"):
                if lease.get("terminal"):
                    self.remove_terminal(row,intent)
                else:
                    self.recovery_attention(row,intent,lease.get("reason") or "lease_inactive")
                continue
            if lease.get("intent_hash") != digest or (lease.get("image_id") and lease["image_id"] != row["image_id"]):
                self.recovery_attention(row,intent,"approved_intent_changed")
                continue
            try:
                self.podman(["start",container_id])
            except Exception:
                final = attempts >= self.recovery_max_attempts
                code = "recovery_attempts_exhausted" if final else "runtime_start_failed"
                self.recovery_attention(row,intent,code,held=not final,attempts=attempts,retry_at=0 if final else retry_at,
                                        recoverable=not final)
                continue
            try:
                container = self.inspect_container(intent,digest)
            except PodmanUnavailable as error:
                self.check_unavailable(row,intent,error)
                continue
            except RuntimeError:
                self.recovery_attention(row,intent,"container_identity_mismatch")
                continue
            if not container:
                self.recovery_attention(row,intent,"container_missing")
                continue
            if container.get("Id") != container_id or str(container.get("Image") or "").removeprefix("sha256:") != expected:
                self.recovery_attention(row,intent,"container_identity_mismatch")
                continue
            if container.get("State",{}).get("Status") != "running":
                final = attempts >= self.recovery_max_attempts
                code = "recovery_attempts_exhausted" if final else "runtime_start_failed"
                self.recovery_attention(row,intent,code,held=not final,attempts=attempts,retry_at=0 if final else retry_at,
                                        recoverable=not final)
                continue
            self.db.execute("UPDATE deployments SET phase='running',recovery_held=1,recovery_attempts=0,recovery_next=0,recovery_error='' WHERE id=?",(intent.deployment_id,))
            self.db.commit()
            self.api_request("POST",f"/api/deployer/v1/deployments/{intent.deployment_id}/observe",{"image_id":row["image_id"]})

    def run(self):
        claims = pacing.WaitingClaim(lambda path, payload, timeout: self.api_request("POST", path, payload, timeout=timeout),
                                     "/api/deployer/v1/claim", poll=pacing.poll_seconds, base_timeout=40)
        while not self.stopping:
            rest = pacing.poll_seconds()
            try:
                self.monitor()
                # The API holds the claim until there is a deployment, but never past
                # the moment a running deployment is due for its next verification.
                envelope=claims.ask(limit=self.monitor_due_in())["deployment"]
                rest = claims.rest()
                if envelope:
                    try: self.deploy(envelope)
                    except Exception:
                        deployment_id=str((envelope.get("intent") or {}).get("deployment_id") or "")
                        if not re.fullmatch(r"dep_[a-f0-9]{32}",deployment_id):
                            raise RuntimeError("Deployment response has no valid resource identity.")
                        self.checkpoint(deployment_id,"needs_attention")
                        self.api_request("POST",f"/api/deployer/v1/deployments/{deployment_id}/observe",{"error_code":"worker_policy_or_runtime_failure"})
            except Exception:
                rest = pacing.poll_seconds()
                self._steady().clear()  # After a control error every deployment is verified again.
                print("Deployment worker paused after a control error; no unrecorded deployment is replayed.",flush=True)
            pacing.pause(rest, lambda: self.stopping)
        for bridge in self.bridges.values(): bridge.close()


def secrets_equal(a,b):
    import hmac
    return hmac.compare_digest(a,b)


def main():
    worker=Worker()
    def stop(*_args): worker.stopping=True
    signal.signal(signal.SIGTERM,stop); signal.signal(signal.SIGINT,stop)
    worker.run()


if __name__=="__main__": main()
