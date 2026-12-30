# SPDX-License-Identifier: AGPL-3.0-or-later
"""From the approved source to an image.

1. The source is checked against the approved hash and unpacked in a closed container.
2. ``fetch`` steps reach only the listed hosts, through the gate, and get no secret.
3. ``build`` steps, where code of the project runs, have no network at all.
4. System packages go into a layer that never sees the source. The build gets them too, because some
   packages are compiled against them.
5. The result is copied into the image that runs. Nothing of the build is kept or shared between apps.
"""
from __future__ import annotations

import hashlib
import io
import json
import shutil
import tarfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from execution_contracts.apps import AppOrder, AppPlan, AppStep

from . import containerfile, sandbox
from .capacity import Capacity, NoRoom, Tail, clean
from .client import Client
from .config import PACKAGE_SOURCES, Settings
from .journal import Journal
from .network import Closed, Networks
from .podman import Podman, PodmanFailed, Stopped, memory_over

WORK = "/work"
HELP_SECONDS = 30


class BuildFailed(RuntimeError):
    def __init__(self, text: str, code: str = "build_failed"):
        super().__init__(text)
        self.code = code


@dataclass
class Built:
    image_id: str
    help_text: str = ""


@dataclass
class Work:
    """One build while it runs. ``cancelled`` is set when the person or the server takes the order back."""

    order: AppOrder
    lease_id: str
    progress: Callable[[str, str], None] = lambda step, log: None
    cancelled: threading.Event = field(default_factory=threading.Event)
    log: Tail = field(default_factory=Tail)
    until: float = 0

    def watch(self) -> None:
        if self.cancelled.is_set():
            raise Stopped("The build was cancelled.", "cancelled")
        if self.until and time.monotonic() > self.until:
            raise Stopped(f"The build took longer than {self.order.plan.limits.build_minutes} minutes and was stopped.", "time_over")


class Builder:
    def __init__(self, podman: Podman, networks: Networks, client: Client, journal: Journal, capacity: Capacity,
                 settings: Settings, folder: Path, platform: str):
        self.podman, self.networks, self.client, self.journal = podman, networks, client, journal
        self.capacity, self.settings, self.folder, self.platform = capacity, settings, folder, platform
        self.layer_lock = threading.Lock()

    def build(self, work: Work) -> Built:
        order, plan = work.order, work.order.plan
        name = f"{self.settings.name_prefix}-b-{order.order_id[4:16]}"
        known = self.journal.image(order.app_id, order.version_id)
        if known and known["plan_sha256"] == order.plan_sha256 and known["source_sha256"] == order.source_sha256 and self.podman.image(known["image_id"]):
            return Built("sha256:" + known["image_id"].removeprefix("sha256:"), known["help_text"])
        self._no_leftovers(name)
        work.progress("waiting for memory", f"This build may use {plan.limits.build_memory_mb} MB of memory. It begins as soon as that much is free.\n")
        self.capacity.wait(name, plan.limits.build_memory_mb, "This build", work.watch)
        folder = self.folder / name
        try:
            work.until = time.monotonic() + plan.limits.build_minutes * 60
            self.capacity.check_disk(plan.limits.build_disk_mb, "This build")
            folder.mkdir(mode=0o700, parents=True)
            work.progress("getting the source", "")
            archive = folder / "source.tar.gz"
            self.client.source(order, work.lease_id, archive, work.watch)
            self.podman.run("volume", "create", *self.podman.labels("work", app=order.app_id), "--opt=o=uid=10001,gid=10001", f"{name}-work")
            facts = self._unpack(work, name, archive)
            archive.unlink()
            image = (self._from_containerfile if plan.mode == "containerfile" else self._from_recipe)(work, name, folder, facts)
            help_text = self.help(plan, image, plan.help_words, name=f"{name}-help") if plan.kind == "command" else ""
            self.journal.put_image(app_id=order.app_id, version_id=order.version_id, plan_sha256=order.plan_sha256,
                                   source_sha256=order.source_sha256, image_id=image, help_text=help_text)
            return Built("sha256:" + image, help_text)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
            try:
                self._no_leftovers(name)
            except RuntimeError:
                pass  # The cleaner comes back to it.
            self.capacity.give_back(name)

    def _no_leftovers(self, name: str) -> None:
        for container in self.podman.containers():
            if container.startswith(name + "-"):
                self.podman.remove_container(container)
        self.podman.remove_network(f"{name}-net")
        self.podman.remove_volume(f"{name}-work")

    # --- the source

    def _unpack(self, work: Work, name: str, archive: Path) -> dict:
        plan = work.order.plan
        settings = {"root": plan.root, "containerfile": plan.containerfile if plan.mode == "containerfile" else "",
                    "max_bytes": plan.limits.build_disk_mb * sandbox.MEGA, "max_files": self.settings.build_files}
        output = Tail(1_000_000)
        with archive.open("rb") as source:
            code = self.podman.stream(
                self.networks.tool("files.py", "unpack", json.dumps(settings), volumes=[f"{name}-work:{WORK}:rw,nosuid,nodev"],
                                   role="build", container=f"{name}-files", keep_input=True, memory_mb=256, app=work.order.app_id),
                sink=output.add, timeout=900, stdin=source, watch=work.watch)
        text = output.text(900_000)
        if code:
            raise BuildFailed(text.strip()[-500:] or "The source could not be unpacked.", "source_not_usable")
        facts = json.loads(text.strip().splitlines()[-1])
        for link in facts.get("skipped", []):
            work.log.add(f"Left out, because it points outside of the project: {link}\n")
        return facts

    # --- a recipe

    def _from_recipe(self, work: Work, name: str, folder: Path, _facts: dict) -> str:
        plan = work.order.plan
        base = self.base_image(work, name, plan)
        tools = self.build_image(work, name, plan)
        if plan.fetch:
            closed = None
            gate = ""
            if plan.build_hosts:
                closed, gate = self.networks.create(f"{name}-net", "build", app=work.order.app_id), f"{name}-gate"
                self.networks.start_gate(gate, closed, hosts=plan.build_hosts, app=work.order.app_id)
            try:
                for number, step in enumerate(plan.fetch, 1):
                    self._step(work, name, step, f"download {number} of {len(plan.fetch)}", tools, closed, gate)
            finally:
                if closed:
                    self.networks.remove(closed.name, gate)
        for number, step in enumerate(plan.build, 1):
            self._step(work, name, step, f"build {number} of {len(plan.build)}", tools, None, "")
        return self._package(work, name, base)

    def _step(self, work: Work, name: str, step: AppStep, title: str, image: str, closed: Closed | None, gate: str) -> None:
        plan = work.order.plan
        work.progress(title, work.log.text())
        shown = " ".join(word if len(word) < 200 and "\n" not in word else "…" for word in step.argv)
        work.log.add(f"\n> {title}: {shown}\n")
        container = f"{name}-step"
        values = {"HOME": f"{WORK}/home", "TMPDIR": f"{WORK}/tmp", "LANG": "C.UTF-8"}
        if closed:
            values.update(sandbox.proxy_environment(*closed.way_out, before=step.environment))
        values.update({key: value for key, value in step.environment.items() if key != "JAVA_TOOL_OPTIONS" or not closed})
        self.podman.remove_container(container)
        arguments = ["run", f"--name={container}", *self.podman.labels("build", app=work.order.app_id),
                     *sandbox.options(memory_mb=plan.limits.build_memory_mb, cpu_millis=self.capacity.build_cpu_millis,
                                      pids=self.settings.build_pids, temporary_mb=min(plan.limits.temporary_mb, plan.limits.build_memory_mb),
                                      network=closed.name if closed else "none", address=closed.app if closed else "",
                                      file_mb=plan.limits.build_disk_mb, shared_mb=self.settings.shared_memory_mb),
                     f"--volume={name}-work:{WORK}:rw,nosuid,nodev",
                     f"--workdir={WORK}/src" + ("" if plan.root in {"", "."} else f"/{plan.root}"),
                     *sandbox.environment(values), *sandbox.program(list(step.argv), image)]
        code = self.podman.stream(arguments, sink=work.log.add, timeout=plan.limits.build_minutes * 60 + 60,
                                  watch=self._watcher(work, title, f"{name}-work"))
        facts = self.podman.container(container)
        self.podman.remove_container(container)
        if not code:
            return
        refused = self.networks.refused(gate) if gate else []
        if facts and memory_over(facts["State"]):
            problem = BuildFailed(f"The step \"{title}\" needed more than {plan.limits.build_memory_mb} MB of memory and was stopped. "
                                  "Give the build more memory.", "build_memory_over")
        elif refused:
            problem = BuildFailed(f"The step \"{title}\" wanted to reach {', '.join(refused[:5])}, which is not in the list of hosts for the build. "
                                  "Add it to the plan if you trust it.", "host_not_allowed")
        elif code in {125, 126, 127}:
            problem = BuildFailed(f"The step \"{title}\" could not be started: {step.argv[0]} was not found or does not run in {plan.build_image}.", "step_not_started")
        else:
            problem = BuildFailed(f"The step \"{title}\" ended with an error (code {code}). The log shows what happened.")
        if not step.optional:
            raise problem
        work.log.add(f"{problem} This step is optional, so the build goes on.\n")

    def _watcher(self, work: Work, title: str, volume: str = "") -> Callable[[], None]:
        limit = work.order.plan.limits.build_disk_mb
        start_free = self.capacity.disk_free_mb()
        seen = {"free": 0.0, "used": time.monotonic(), "told": time.monotonic(), "text": 0.0}

        def watch() -> None:
            work.watch()
            now = time.monotonic()
            if now - seen["free"] >= self.settings.disk_check_seconds:
                seen["free"] = now
                free = self.capacity.disk_free_mb()
                if free < self.settings.disk_reserve_mb // 2:
                    raise Stopped("The build was stopped because the disk of this computer is nearly full.", "disk_full")
                # A quick look costs nothing. Only when much space went away the exact size is counted.
                if volume and (start_free - free > limit // 2 or now - seen["used"] >= 30):
                    seen["used"] = now
                    try:
                        used = self.podman.used_mb(volume)
                    except (RuntimeError, ValueError):
                        used = 0
                    if used > limit:
                        raise Stopped(f"The build used more than its {limit} MB of disk space and was stopped.", "build_disk_over")
                elif not volume and start_free - free > limit:
                    raise Stopped(f"The build used more than its {limit} MB of disk space and was stopped.", "build_disk_over")
            if now - seen["told"] >= self.settings.progress_seconds and work.log.changed_at > seen["text"]:
                seen["told"], seen["text"] = now, work.log.changed_at
                work.progress(title, work.log.text())

        return watch

    # --- images

    def pull(self, work: Work, image: str) -> str:
        """The number of an image from an admitted registry; it is downloaded when it is not here yet."""
        try:
            image = containerfile.full_name(image, self.settings.registries)
        except containerfile.NotAllowed as exc:
            raise BuildFailed(str(exc), "registry_not_allowed") from None
        facts = self.podman.image(image)
        if facts is None:
            work.progress(f"getting the image {image}", work.log.text())
            code = self.podman.stream(["pull", "--quiet", f"--platform={self.platform}", image], sink=work.log.add,
                                      timeout=self.settings.pull_seconds, watch=self._watcher(work, "getting the image"))
            facts = self.podman.image(image) if not code else None
            if facts is None:
                raise BuildFailed(f"The image {image} could not be downloaded. Check its name and the internet connection.", "image_not_found")
        return facts["Id"]

    def _check_later(self, number: str, title: str) -> None:
        """The build tool also carries out what an image brings along for the next build, so that is checked too."""
        later = ((self.podman.image(number) or {}).get("Config") or {}).get("OnBuild") or []
        if later:
            try:
                containerfile.check_later(title, later, self.settings.registries)
            except containerfile.NotAllowed as exc:
                raise BuildFailed(str(exc), "containerfile_not_allowed") from None

    def _os_release(self, image: str, name: str) -> dict[str, str]:
        container = f"{name}-look"
        self.podman.remove_container(container)
        self.podman.run("create", f"--name={container}", *self.podman.labels("build"), "--pull=never", "--network=none", image, "none")
        try:
            for place in ("/usr/lib/os-release", "/etc/os-release"):
                try:
                    with tarfile.open(fileobj=io.BytesIO(self.podman.run("cp", f"{container}:{place}", "-"))) as archive:
                        text = next(archive.extractfile(item).read(20_000).decode("utf-8", "replace") for item in archive if item.isreg())  # type: ignore[union-attr]
                        return {key: value.strip('"\'') for key, _, value in (line.partition("=") for line in text.splitlines())}
                except (PodmanFailed, tarfile.TarError, StopIteration):
                    continue
            return {}
        finally:
            self.podman.remove_container(container)

    def _package_tool(self, image: str, name: str) -> str:
        """Which kind of system an image is, by its package tool; empty when it has none that is known."""
        release = self._os_release(image, name)
        return next((value for value in [release.get("ID", ""), *release.get("ID_LIKE", "").split()] if value in PACKAGE_SOURCES), "")

    def build_image(self, work: Work, name: str, plan: AppPlan) -> str:
        """The image for downloading and building. The names of packages differ between systems, so it gets them only when it is of the same kind."""
        image = self.pull(work, plan.build_image)
        if not plan.system_packages:
            return image
        same = image == self.pull(work, plan.run_image)
        ours, theirs = "" if same else self._package_tool(image, name), "" if same else self._package_tool(self.pull(work, plan.run_image), name)
        if same or ours and PACKAGE_SOURCES[ours][0] == PACKAGE_SOURCES[theirs][0]:
            return self._with_packages(work, name, plan, image, plan.build_image)
        work.log.add(f"The system packages are only in the image that runs, because {plan.build_image} is another kind of system.\n")
        return image

    def base_image(self, work: Work, name: str, plan: AppPlan) -> str:
        """The image that the program runs on, with system packages when the plan names some."""
        base = self.pull(work, plan.run_image)
        return self._with_packages(work, name, plan, base, plan.run_image) if plan.system_packages else base

    def _with_packages(self, work: Work, name: str, plan: AppPlan, base: str, title: str) -> str:
        packages = sorted(set(plan.system_packages))
        layer = hashlib.sha256(json.dumps([base, packages]).encode()).hexdigest()[:24]
        while not self.layer_lock.acquire(timeout=1):  # Another build may install packages for minutes.
            work.watch()
        try:
            known = self.journal.layer(layer, newest=time.time() - self.settings.system_layer_days * 86_400)
            if known and self.podman.image(known):
                return known
            work.progress("installing system packages", work.log.text())
            work.log.add(f"\n> system packages: {' '.join(packages)}\n")
            kind = self._package_tool(base, name)
            if not kind:
                raise BuildFailed(f"System packages cannot be installed in {title}, because it has no known package tool. "
                                  "Choose an image with Debian, Ubuntu or Alpine.", "packages_not_supported")
            tool, hosts = PACKAGE_SOURCES[kind]
            install = {
                "apt": "apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends {} && rm -rf /var/lib/apt/lists/* /var/cache/apt/*",
                "apk": "apk add --no-cache {}",
                "dnf": "if command -v microdnf >/dev/null; then microdnf install -y {0} && microdnf clean all; else dnf install -y {0} && dnf clean all; fi",
            }[tool].format(" ".join(packages))
            self._check_later(base, title)
            folder = self.folder / name / "layer"
            shutil.rmtree(folder, ignore_errors=True)
            (folder / "empty").mkdir(parents=True, exist_ok=True)
            (folder / "Containerfile").write_text(f"FROM {base}\nUSER 0\nRUN {install}\n", encoding="utf-8")
            tag = f"localhost/{self.settings.name_prefix}-system:{layer}"
            self._podman_build(work, name, folder / "Containerfile", folder / "empty", tag, hosts=[*hosts, *self.settings.package_hosts],
                               title="installing system packages", labels=self.podman.labels("layer"))
            image = self.podman.image(tag)
            if image is None:
                raise BuildFailed("The system packages could not be installed.", "packages_failed")
            self.journal.put_layer(layer, image["Id"])
            return image["Id"]
        finally:
            self.layer_lock.release()

    def _podman_build(self, work: Work, name: str, file: Path, context: Path | str, tag: str, *, hosts: list[str], title: str,
                      labels: list[str], ignore: Path | None = None) -> None:
        """``podman build`` in a closed network. Its cache folder belongs to this build only."""
        plan, app = work.order.plan, work.order.app_id
        closed = self.networks.create(f"{name}-net", "build", app=app)
        gate, anchor = f"{name}-gate", f"{name}-anchor"
        scratch = self.folder / name / "scratch"
        scratch.mkdir(mode=0o700, exist_ok=True)
        try:
            words = []
            if hosts:
                self.networks.start_gate(gate, closed, hosts=hosts, app=app)
                words = [f"--build-arg={key}={value}" for key, value in sandbox.proxy_environment(*closed.way_out).items()
                         if key.lower() in {"http_proxy", "https_proxy", "no_proxy"}]
            # The build tool cannot join a named network without administrator rights. It joins the closed
            # network of a small container that only waits.
            hold = self.networks.tool("probe.py", "hold", "{}", role="build", network=closed.name, address=closed.app, container=anchor, app=app)
            self.podman.run(hold[0], "--detach", *hold[1:])
            place = (self.podman.container(anchor) or {}).get("NetworkSettings", {}).get("SandboxKey", "")
            if not place.startswith("/"):
                raise BuildFailed("The closed network for the build could not be made.", "network_failed")
            memory = plan.limits.build_memory_mb * sandbox.MEGA
            processes = self.settings.build_pids * 4
            code = self.podman.stream(
                ["build", "--no-cache", "--layers=false", "--force-rm", "--pull=never", f"--network=ns:{place}", "--http-proxy=false",
                 f"--memory={memory}", f"--memory-swap={memory}", "--cpu-period=100000", f"--cpu-quota={self.capacity.build_cpu_millis * 100}",
                 f"--ulimit=nproc={processes}:{processes}", "--ulimit=core=0:0", f"--platform={self.platform}", *words, *labels,
                 *([f"--ignorefile={ignore}"] if ignore else []), f"--tag={tag}", f"--file={file}", str(context)],
                sink=work.log.add, timeout=plan.limits.build_minutes * 60 + 60, watch=self._watcher(work, title),
                environment={"TMPDIR": str(scratch), "BUILDAH_ISOLATION": "rootless"})
            if code:
                refused = self.networks.refused(gate) if hosts else []
                if refused:
                    raise BuildFailed(f"The build wanted to reach {', '.join(refused[:5])}, which is not in the list of hosts for the build. "
                                      "Add it to the plan if you trust it.", "host_not_allowed")
                raise BuildFailed(f"{title.capitalize()} ended with an error. The log shows what happened.",
                                  "packages_failed" if "system" in title else "build_failed")
        finally:
            self.networks.remove(closed.name, anchor, gate)
            try:  # The scratch folder can hold files with other user numbers.
                self.podman.run("unshare", "rm", "-rf", str(scratch))
            except RuntimeError:
                pass

    def _package(self, work: Work, name: str, base: str) -> str:
        """Copies the finished program into the image that runs, and nothing else."""
        plan, order = work.order.plan, work.order
        work.progress("making the image", work.log.text())
        settings, volume = json.dumps({"root": plan.root}), [f"{name}-work:{WORK}:ro,nosuid,nodev"]
        size = json.loads(self.podman.text(*self.networks.tool("files.py", "look", settings, volumes=volume, role="build", app=order.app_id), timeout=300))
        self.capacity.check_disk(size["bytes"] // sandbox.MEGA + 1, "The finished program")
        container = f"{name}-image"
        self.podman.remove_container(container)
        self.podman.run("create", f"--name={container}", *self.podman.labels("build", app=order.app_id), "--pull=never", "--network=none",
                        "--http-proxy=false", base, "none")
        self.podman.pour(self.networks.tool("files.py", "pack", settings, volumes=volume, role="build", app=order.app_id, memory_mb=256),
                         ["cp", "-", f"{container}:/"], timeout=1800, watch=self._watcher(work, "making the image", f"{name}-work"))
        labels = [f"--change=LABEL {label.removeprefix('--label=')}" for label in
                  self.podman.labels("app", app=order.app_id, version=order.version_id, plan=order.plan_sha256)]
        # ``commit`` prints the number of the image; it is the name for everything that follows.
        image = self.podman.text("commit", "--quiet", "--change=WORKDIR /app", "--change=ENTRYPOINT []", "--change=CMD []",
                                 "--change=USER 10001:10001", *labels, container, self._tag(order), timeout=1800).splitlines()[-1]
        self.podman.remove_container(container)
        return self._checked(order, image)

    def _tag(self, order: AppOrder) -> str:
        return f"localhost/{self.settings.name_prefix}-app-{order.app_id[4:]}:{order.version_id[4:]}"

    def _checked(self, order: AppOrder, image: str) -> str:
        facts = self.podman.image(image)
        labels = (facts or {}).get("Labels") or {}
        if facts is None or labels.get("lynewright.app-id") != order.app_id or labels.get("lynewright.app-plan") != order.plan_sha256:
            raise BuildFailed("The image could not be made.", "image_failed")
        return facts["Id"]

    # --- a container file of the project

    def _from_containerfile(self, work: Work, name: str, folder: Path, facts: dict) -> str:
        order, plan = work.order, work.order.plan
        try:
            text, images = containerfile.check(facts["containerfile"], self.settings.registries, platform=self.platform)
            if plan.system_packages:
                raise containerfile.NotAllowed("System packages belong into the container file itself.")
        except containerfile.NotAllowed as exc:
            raise BuildFailed(str(exc), "containerfile_not_allowed") from None
        for image in images:
            self._check_later(self.pull(work, image), image)
        file = folder / "Containerfile"
        file.write_text(text, encoding="utf-8", newline="\n")  # What was checked and written anew, never the file of the project.
        ignore = folder / "ignore"
        ignore.write_text(facts.get("ignore", ""), encoding="utf-8")
        place = self.podman.text("volume", "inspect", "--format={{.Mountpoint}}", f"{name}-work")
        context = f"{place}/src" + ("" if facts["context"] in {"", "."} else f"/{facts['context']}")
        work.progress("building the image", work.log.text())
        self._podman_build(work, name, file, context, self._tag(order), hosts=list(plan.build_hosts), title="building the image", ignore=ignore,
                           labels=self.podman.labels("app", app=order.app_id, version=order.version_id, plan=order.plan_sha256))
        return self._checked(order, self._tag(order))

    # --- what a command-line program says about itself

    def help(self, plan: AppPlan, image: str, words: list[str], *, name: str) -> str:
        """Runs the program once with the given words, closed and without secrets or data."""
        output = Tail(200_000)
        self.podman.remove_container(name)
        try:
            self.podman.stream(
                ["run", f"--name={name}", *self.podman.labels("job"),
                 *sandbox.options(memory_mb=plan.limits.memory_mb, cpu_millis=plan.limits.cpu_millis, pids=plan.limits.pids,
                                  temporary_mb=plan.limits.temporary_mb, shared_mb=self.settings.shared_memory_mb),
                 *sandbox.environment({**sandbox.run_environment(plan), "COLUMNS": "200", "NO_COLOR": "1", "TERM": "dumb"}),
                 *sandbox.program([*plan.argv, *words] if plan.argv else [], image), *([] if plan.argv else words)],
                sink=output.add, timeout=HELP_SECONDS)
        except Stopped:
            output.add("\n(The program did not end by itself and was stopped.)\n")
        finally:
            self.podman.remove_container(name)
        text = clean(bytes(output.data), [], 200_000)
        return text[:60_000]


__all__ = ["Built", "BuildFailed", "Builder", "NoRoom", "Work"]
