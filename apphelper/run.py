# SPDX-License-Identifier: AGPL-3.0-or-later
"""Starts apps, watches them, starts them again after a fault, and replaces a version only by a healthy one.

An *instance* is one running copy: a container, its closed network, its gate and its secrets. A new version
is a new instance next to the old one. The journal says which instance is in use.
"""
from __future__ import annotations

import json
import secrets
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from execution_contracts.apps import AppOrder, AppPlan, AppReport

from . import sandbox
from .capacity import Capacity, NoRoom, Tail, hide
from .config import Settings
from .door import healthy
from .journal import Journal
from .lanes import Lanes
from .network import Closed, Networks
from .podman import Podman, PodmanFailed, PodmanUnknown, cgroup_use, memory_over

ALIVE = {"running", "unhealthy"}
SECRETS_NEEDED = "secrets_needed"  # The server answers this with a new start order that brings the values.


class StartFailed(RuntimeError):
    def __init__(self, text: str, code: str, log: str = ""):
        super().__init__(text)
        self.code, self.log = code, log


def pause_seconds(restarts: int, first: int, longest: int) -> int:
    """5, 10, 20, 40 … until the longest pause."""
    return min(longest, first * 2 ** min(max(restarts - 1, 0), 30))


def _go_on(stop: Callable[[], bool]) -> None:
    if stop():
        raise StartFailed("The start was cancelled.", "cancelled")


class Runner:
    def __init__(self, podman: Podman, networks: Networks, journal: Journal, capacity: Capacity, settings: Settings,
                 folder: Path, *, init: bool = False, wake: Callable[[], None] = lambda: None):
        self.podman, self.networks, self.journal, self.capacity = podman, networks, journal, capacity
        self.settings, self.folder, self.init, self.wake = settings, folder, init, wake
        self.lanes = Lanes(max(4, settings.max_starts * 2), "app")
        self.checks = ThreadPoolExecutor(16, thread_name_prefix="health")
        self.hidden: dict[str, list[str]] = {}
        self.failures: dict[str, int] = {}
        self.next_check: dict[str, float] = {}
        self.checking: set[str] = set()
        self.well_since: dict[str, float] = {}
        self.processor: dict[str, tuple[float, int]] = {}
        self.groups: dict[str, str] = {}
        self.look_now = threading.Event()
        self.stopping = threading.Event()
        self.told: set[tuple] = set()
        self.making: set[str] = set()  # Names of instances that are not in the journal yet.

    # --- reports

    def report(self, app: dict, state: str, *, lease_id: str = "", order_id: str = "", version_id: str = "", step: str = "",
               error_code: str = "", error: str = "", log: str = "", image_id: str = "", help_text: str = "",
               use: tuple[int, float | None] | None = None) -> AppReport:
        hidden = self.hidden.get(app["app_id"], [])
        report = AppReport(
            app_id=app["app_id"], version_id=version_id or app["version_id"], order_id=order_id, state=state, step=step[:80], image_id=image_id,
            error_code=error_code, error=hide(error, hidden)[:4000], log_tail=hide(log, hidden)[-16_000:], help_text=hide(help_text, hidden)[:60_000],
            restarts=int(app.get("restarts") or 0), memory_mb=use[0] if use else None, cpu_percent=use[1] if use else None, observed_at=time.time())
        self.journal.queue_report(report.model_dump_json(), lease_id)
        self.wake()
        return report

    # --- one instance

    def door(self, instance: dict) -> Path:
        return self.folder / "doors" / instance["base"] / "in"

    def data_volume(self, app_id: str) -> str:
        return f"{self.settings.name_prefix}-data-{app_id[4:]}"

    def _create(self, app: dict, plan: AppPlan, values: dict[str, str] | None, kept: dict[str, str] | None = None) -> dict:
        """Everything of an instance, not started yet. Secrets are new values or the names of kept ones."""
        base = f"{self.settings.name_prefix}-{app['app_id'][4:16]}-{secrets.token_hex(3)}"
        instance = {"base": base, "network": "", "gate": "", "container": "", "secrets": dict(kept or {}),
                    "version_id": app["version_id"], "image_id": app["image_id"], "plan_sha256": app["plan_sha256"]}
        self.making.add(base)
        try:
            service, app_id = plan.kind == "service", app["app_id"]
            closed: Closed | None = None
            if service or plan.hosts:
                closed = self.networks.create(f"{base}-net", "app", app=app_id)
                instance["network"], instance["gate"] = closed.name, f"{base}-gate"
                self.networks.start_gate(instance["gate"], closed, hosts=plan.hosts, app=app_id, target_port=plan.port,
                                         door=self.door(instance).parent if service else None)
            for number, (name, value) in enumerate((values or {}).items()):
                stored = f"{base}-sec-{number}"
                # Through the input, so the value is in no command line.
                self.podman.run("secret", "create", *self.podman.labels("secret", app=app_id), stored, "-", stdin=value.encode())
                instance["secrets"][name] = stored
            if plan.kind != "command":
                instance["container"] = base
                self.podman.run("create", f"--name={base}", *self.podman.labels("app", app=app_id, version=app["version_id"], plan=app["plan_sha256"]),
                                *self.program_options(app_id, app["slug"], plan, instance, closed),
                                *sandbox.program(list(plan.argv), app["image_id"].removeprefix("sha256:")))
            return instance
        except BaseException:
            self._drop(instance, keep_secrets=set((kept or {}).values()))
            raise
        finally:
            self.making.discard(base)

    def program_options(self, app_id: str, slug: str, plan: AppPlan, instance: dict, closed: Closed | None, *, extra: dict[str, str] | None = None,
                        fixed_address: bool = True) -> list[str]:
        """The options of a container that runs the program: as a service, in the background or for one job."""
        limits = plan.limits
        out = closed.way_out if closed and plan.hosts else None
        values = sandbox.options(memory_mb=limits.memory_mb, cpu_millis=limits.cpu_millis, pids=limits.pids, temporary_mb=limits.temporary_mb,
                                 network=closed.name if closed else "none", address=closed.app if closed and fixed_address else "",
                                 log_mb=self.settings.log_mb, init=self.init, file_mb=limits.data_mb if plan.data_path else 0,
                                 shared_mb=self.settings.shared_memory_mb)
        values += [f"--hostname={slug}", f"--stop-timeout={self.settings.stop_seconds}"]
        values += sandbox.environment({**sandbox.run_environment(plan, out), **(extra or {})})
        values += [f"--secret={stored},type=env,target={name}" for name, stored in instance["secrets"].items()]
        if plan.data_path:
            volume, first = self.data_volume(app_id), False
            try:
                self.podman.run("volume", "exists", volume)
            except PodmanFailed:
                first = True
                self.podman.run("volume", "create", *self.podman.labels("data", app=app_id), "--opt=o=uid=10001,gid=10001", volume)
            # The first time files that the image has in this place are taken over and given to the program.
            values.append(f"--volume={volume}:{plan.data_path}:rw,nosuid,nodev{',U' if first else ''}")
        return values

    def _drop(self, instance: dict, *, keep_secrets: set[str] = frozenset()) -> None:  # type: ignore[assignment]
        """Removes an instance. Anything that stays because Podman is silent is found again by the cleaner."""
        for step in (lambda: instance.get("container") and self.podman.remove_container(instance["container"], seconds=self.settings.stop_seconds),
                     lambda: instance.get("gate") and self.podman.remove_container(instance["gate"]),
                     lambda: instance.get("network") and self.podman.remove_network(instance["network"]),
                     *[lambda name=name: self.podman.remove_secret(name) for name in instance.get("secrets", {}).values() if name not in keep_secrets]):
            try:
                step()
            except (PodmanFailed, PodmanUnknown):
                pass
        if instance.get("base"):
            shutil.rmtree(self.folder / "doors" / instance["base"], ignore_errors=True)

    def logs(self, container: str, lines: int = 200, hidden: list[str] | None = None, limit: int = 16_000) -> str:
        if not container:
            return ""
        output = Tail(2_000_000)
        try:
            self.podman.stream(["logs", f"--tail={lines}", container], sink=output.add, timeout=20)
        except RuntimeError:
            pass
        return output.text(limit, hidden)

    def _wait_well(self, instance: dict, plan: AppPlan, stop: Callable[[], bool]) -> None:
        """Until the program is healthy, or until ``stop`` says so. Raises ``StartFailed`` with a reason that a person understands."""
        until = time.monotonic() + (plan.health.start_seconds if plan.kind == "service" else self.settings.settle_seconds)
        reason = ""
        while True:
            _go_on(stop)
            facts = self.podman.container(instance["container"])
            if facts is None or not facts["State"].get("Running"):
                raise StartFailed(*self._why(facts, plan))
            if plan.kind == "service":
                well, reason = healthy(self.door(instance), plan.health.path, plan.port, timeout=5, stop=stop)
                if well:
                    return
            if time.monotonic() >= until:
                if plan.kind != "service":
                    return
                raise StartFailed(f"The program did not become ready within {plan.health.start_seconds} seconds. {reason}", "not_healthy")
            time.sleep(0.5)

    @staticmethod
    def _why(facts: dict | None, plan: AppPlan) -> tuple[str, str]:
        if facts is None:
            return "The container of the program is missing.", "container_missing"
        state = facts["State"]
        if memory_over(state):
            return (f"The program was ended by force. Most likely it used more than its {plan.limits.memory_mb} MB of memory. Give it more if it needs it.", "memory_over")
        if state.get("ExitCode") in {126, 127} or state.get("Error"):
            words = plan.argv[0] if plan.argv else "the program"
            return f"The program could not be started: {words} was not found or cannot run. {state.get('Error') or ''}".strip(), "program_not_started"
        return f"The program ended by itself with code {state.get('ExitCode')}.", "program_ended"

    # --- orders

    def start(self, order: AppOrder, values: dict[str, str], stop: threading.Event) -> dict:
        """Starts the version of the order. The old version goes on when the new one is not healthy."""
        plan, app_id = order.plan, order.app_id
        image = self.podman.image(order.image_id.removeprefix("sha256:"))
        labels = (image or {}).get("Labels") or {}
        if image is None:
            raise StartFailed("The finished program is not on this computer any more. Build it again.", "image_missing")
        if labels.get("lynewright.app-id") != app_id or labels.get("lynewright.app-plan") != order.plan_sha256:
            raise StartFailed("The image does not belong to the approved plan.", "image_not_approved")
        if plan.data_path and not plan.limits.data_mb:
            raise StartFailed("The plan has a data folder but allows 0 MB for it. Give it some space.", "no_data_space")
        missing = [item.name for item in plan.secrets if item.name not in values]
        if missing:
            raise StartFailed(f"These secrets have no value: {', '.join(missing)}. Store them under Credentials.", "secret_missing")
        old = self.journal.app(app_id)
        old_instance = json.loads(old["instance_json"]) if old else {}
        running = bool(old and old["desired"] == "running" and old_instance.get("base"))
        app = {"app_id": app_id, "slug": order.slug, "project_id": order.project_id, "version_id": order.version_id,
               "plan_sha256": order.plan_sha256, "plan_json": plan.model_dump_json(), "image_id": order.image_id, "desired": "running"}
        if running and order.action == "start" and old["state"] == "running" and old_instance.get("version_id") == order.version_id \
                and old_instance.get("image_id") == order.image_id and old_instance.get("plan_sha256") == order.plan_sha256:
            return old
        others = sum(1 for row in self.journal.apps() if row["desired"] == "running" and row["app_id"] != app_id)
        if others >= self.settings.max_apps:
            raise StartFailed(f"{others} apps already run on this computer; more are not allowed. Stop one first.", "too_many_apps")
        self.hidden[app_id] = sorted({*self.hidden.get(app_id, []), *values.values()})
        memory = 0 if plan.kind == "command" else plan.limits.memory_mb
        old_plan = AppPlan.model_validate_json(old["plan_json"]) if running else None
        # Two copies never write into the same data, and a background program never works twice.
        alone = bool(old_plan and (plan.data_path or old_plan.data_path or plan.kind == "background" or old_plan.kind == "background"
                                   or not self.capacity.fits(memory)))
        new: dict = {}
        paused = False
        try:
            if running and alone and old_instance.get("container"):
                paused = True
                self.podman.run("stop", f"--time={self.settings.stop_seconds}", old_instance["container"],
                                timeout=self.settings.podman_seconds + self.settings.stop_seconds)
                self.capacity.give_back(f"app:{app_id}")
            if paused:
                self.capacity.take(f"new:{app_id}", memory, "This app")  # The old one is down: no waiting.
            else:
                self.capacity.wait(f"new:{app_id}", memory, "This app", lambda: _go_on(stop.is_set), patience=0)
            new = self._create(app, plan, {item.name: values[item.name] for item in plan.secrets})
            self.making.add(new["base"])
            if new["container"]:
                self.podman.run("start", new["container"])
                self._wait_well(new, plan, stop.is_set)
        except BaseException as exc:
            log = self.logs(new.get("container", ""), hidden=self.hidden[app_id])
            self._drop(new)
            self.making.discard(new.get("base", ""))
            self.capacity.give_back(f"new:{app_id}")
            if running:
                if paused:
                    self._again(old, old_instance, old_plan)
            else:
                self.journal.put_app(**{**app, "desired": "stopped", "state": "failed", "instance_json": "{}", "restarts": 0,
                                        "error_code": getattr(exc, "code", "") if isinstance(getattr(exc, "code", ""), str) else "", "error": str(exc)[:1000]})
            if isinstance(exc, StartFailed):
                exc.log = log
                raise
            if isinstance(exc, NoRoom):
                raise StartFailed(str(exc), exc.code) from None
            if isinstance(exc, PodmanUnknown):
                raise StartFailed("Podman on this computer does not answer. Try again in a few minutes.", "podman_silent") from None
            if isinstance(exc, PodmanFailed):
                raise StartFailed(f"The program could not be started: {exc}", "program_not_started", log) from None
            raise
        self.capacity.give_back(f"new:{app_id}")
        self.capacity.promise(f"app:{app_id}", memory)
        self.journal.put_app(**{**app, "state": "running", "instance_json": json.dumps(new), "restarts": 0, "next_start": 0, "error_code": "", "error": ""})
        self.making.discard(new["base"])
        self._fresh(app_id)
        self.hidden[app_id] = sorted(set(values.values()))
        if old_instance.get("base"):
            self._drop(old_instance)
        return self.journal.app(app_id)  # type: ignore[return-value]

    def _fresh(self, app_id: str) -> None:
        self.failures.pop(app_id, None)
        self.told = {item for item in self.told if item[0] != app_id}
        self.processor.pop(app_id, None)
        self.groups.pop(app_id, None)
        self.well_since[app_id] = time.monotonic()
        self.next_check[app_id] = time.monotonic() + 5

    def _again(self, app: dict, instance: dict, plan: AppPlan) -> None:
        """The old version goes on after a new one did not work."""
        try:
            self.capacity.promise(f"app:{app['app_id']}", plan.limits.memory_mb)
            self.podman.run("start", instance["container"])
            self._wait_well(instance, plan, lambda: self.lanes.followed(app["app_id"]))
            self.journal.change_app(app["app_id"], state="running")
            self._fresh(app["app_id"])
        except (StartFailed, PodmanFailed, PodmanUnknown):
            self.look_now.set()  # The watcher sees that it does not run and starts it with pauses.

    def stop(self, app_id: str) -> tuple[dict | None, str]:
        """Stops the app on purpose. Data and images stay."""
        app = self.journal.app(app_id)
        if app is None:
            return None, ""
        self.journal.change_app(app_id, desired="stopped")
        instance = json.loads(app["instance_json"])
        log = ""
        if instance.get("container"):
            if self.podman.container(instance["container"]) is not None:
                self.podman.run("stop", f"--time={self.settings.stop_seconds}", instance["container"],
                                timeout=self.settings.podman_seconds + self.settings.stop_seconds)
            log = self.logs(instance["container"], hidden=self.hidden.get(app_id, []))
        self._drop(instance)
        self.capacity.give_back(f"app:{app_id}")
        self.journal.change_app(app_id, state="stopped", instance_json="{}", restarts=0, next_start=0, error_code="", error="")
        return self.journal.app(app_id), log

    def remove(self, app_id: str, *, remove_data: bool) -> None:
        self.stop(app_id)
        for container in self.podman.containers().values():
            if (container.get("Labels") or {}).get("lynewright.app-id") == app_id:
                self.podman.remove_container(container["Names"][0])
        for row in [row for row in self.journal.images() if row["app_id"] == app_id]:
            self.podman.remove_image(row["image_id"])
        for image in self.podman.ours("image"):
            if image["labels"].get("lynewright.app-id") == app_id:
                self.podman.remove_image(image["name"])
        if remove_data and not self.podman.remove_volume(self.data_volume(app_id)):
            raise PodmanFailed("The data of the app could not be removed yet.", 125)
        self.journal.drop_app(app_id)
        self.hidden.pop(app_id, None)

    # --- after a fault

    def _later(self, app: dict, plan: AppPlan, text: str, code: str, log: str, *, clean_end: bool = False) -> None:
        """Decides what happens after the program ended or stopped answering."""
        app_id, rule = app["app_id"], plan.restart
        if rule.when == "never" or (rule.when == "on_failure" and clean_end):
            state = "stopped" if clean_end else "failed"
            self.journal.change_app(app_id, state=state, desired="stopped", error_code="" if clean_end else code, error="" if clean_end else text)
            self.capacity.give_back(f"app:{app_id}")
            self.report(app, state, error_code="" if clean_end else code, error="" if clean_end else text, log=log)
            return
        restarts = app["restarts"] + 1
        if rule.limit and restarts > rule.limit:
            words = f"{text} It was started again {rule.limit} times without success, so it stays stopped. Look at the log, then start it again."
            self.journal.change_app(app_id, state="failed", desired="stopped", error_code="restarts_used_up", error=words)
            self.capacity.give_back(f"app:{app_id}")
            self.report(app, "failed", error_code="restarts_used_up", error=words, log=log)
            return
        pause = pause_seconds(restarts, rule.first_pause_seconds, rule.longest_pause_seconds)
        self.journal.change_app(app_id, state="waiting_to_restart", restarts=restarts, next_start=time.time() + pause, error_code=code, error=text)
        self.report({**app, "restarts": restarts}, "waiting_to_restart", error_code=code,
                    error=f"{text} It is started again in {pause} seconds.", log=log)

    def _ended(self, app_id: str) -> None:
        """The watcher saw that a container does not run. Podman is asked once more before anything happens."""
        app = self.journal.app(app_id)
        if not app or app["desired"] != "running" or app["state"] not in ALIVE:
            return
        plan, instance = AppPlan.model_validate_json(app["plan_json"]), json.loads(app["instance_json"])
        try:
            facts = self.podman.container(instance["container"])
        except (PodmanUnknown, PodmanFailed):
            return
        if facts is not None and facts["State"].get("Status") in {"running", "stopping", "restarting"}:
            return
        text, code = self._why(facts, plan)
        clean_end = code == "program_ended" and facts is not None and facts["State"].get("ExitCode") == 0
        self._later(app, plan, text, code, self.logs(instance["container"], hidden=self.hidden.get(app_id, [])), clean_end=clean_end)

    def _silent(self, app_id: str, reason: str) -> None:
        """The program runs but does not answer."""
        app = self.journal.app(app_id)
        if not app or app["desired"] != "running" or app["state"] not in ALIVE:
            return
        plan, instance = AppPlan.model_validate_json(app["plan_json"]), json.loads(app["instance_json"])
        well, _ = healthy(self.door(instance), plan.health.path, plan.port)
        if well:
            return
        try:
            facts = self.podman.container(instance["container"])
        except (PodmanUnknown, PodmanFailed):
            return
        if facts is None or not facts["State"].get("Running"):
            return self._ended(app_id)  # It does not answer because it ended; that has a better reason.
        log = self.logs(instance["container"], hidden=self.hidden.get(app_id, []))
        self.journal.change_app(app_id, state="unhealthy", error_code="not_healthy", error=reason)
        self.report(app, "unhealthy", error_code="not_healthy", error=reason, log=log)
        if plan.restart.when == "never":
            return
        try:
            self.podman.run("stop", f"--time={self.settings.stop_seconds}", instance["container"],
                            timeout=self.settings.podman_seconds + self.settings.stop_seconds)
        except (PodmanUnknown, PodmanFailed):
            return
        self._later(self.journal.app(app_id) or app, plan, reason, "not_healthy", log)

    def _restart(self, app_id: str, *, counted: bool = True) -> None:
        app = self.journal.app(app_id)
        if not app or app["desired"] != "running" or app["state"] in ALIVE and counted:
            return
        plan, instance = AppPlan.model_validate_json(app["plan_json"]), json.loads(app["instance_json"])
        try:
            self.capacity.take(f"app:{app_id}", 0 if plan.kind == "command" else plan.limits.memory_mb, "This app")
            self.report(app, "starting")
            try:
                self._wake_instance(instance, plan)
            except PodmanFailed:
                instance = self._renew(app, plan, instance)
            if instance["container"]:
                self._wait_well(instance, plan, lambda: self.lanes.followed(app_id))  # An order, such as a stop, does not wait for this.
        except (PodmanUnknown, NoRoom) as exc:
            # Nothing was learned about the app, so this does not count as one of its faults.
            self.journal.change_app(app_id, state="waiting_to_restart", next_start=time.time() + 30)
            self.report(app, "waiting_to_restart", error_code=getattr(exc, "code", "podman_silent"), error=str(exc))
            return
        except StartFailed as exc:
            if exc.code == SECRETS_NEEDED:
                self.journal.change_app(app_id, state="waiting_to_restart", next_start=time.time() + 300, error_code=exc.code, error=str(exc))
                self.report(app, "waiting_to_restart", error_code=exc.code, error=str(exc))
                return
            if exc.code == "cancelled":  # The order that waits comes next. If it changes nothing, the start is tried again.
                self.journal.change_app(app_id, state="waiting_to_restart", next_start=time.time() + 5)
                return
            log = self.logs(instance.get("container", ""), hidden=self.hidden.get(app_id, []))
            try:
                self.podman.run("stop", f"--time={self.settings.stop_seconds}", instance["container"],
                                timeout=self.settings.podman_seconds + self.settings.stop_seconds)
            except (PodmanUnknown, PodmanFailed):
                pass
            self._later(app, plan, str(exc), exc.code, log)
            return
        except PodmanFailed as exc:
            self._later(app, plan, f"The program could not be started: {exc}", "program_not_started", "")
            return
        self.journal.change_app(app_id, state="running", next_start=0, error_code="", error="")
        self._fresh(app_id)
        self.report(self.journal.app(app_id) or app, "running")

    def _wake_instance(self, instance: dict, plan: AppPlan) -> None:
        """Starts the existing containers again, for example after the computer was off."""
        if not instance.get("base"):
            raise PodmanFailed("There is no instance.", 125)
        if instance["gate"]:
            facts = self.podman.container(instance["gate"])
            if facts is None:
                raise PodmanFailed("The gate is missing.", 125)
            if not facts["State"].get("Running"):
                self.podman.run("start", instance["gate"])
                self.networks.wait_gate(instance["gate"])
        if instance["container"]:
            facts = self.podman.container(instance["container"])
            if facts is None:
                raise PodmanFailed("The container is missing.", 125)
            if not facts["State"].get("Running"):
                self.podman.run("start", instance["container"])

    def _renew(self, app: dict, plan: AppPlan, instance: dict) -> dict:
        """A new instance of the same approved version, with the stored secrets."""
        kept = instance.get("secrets", {})
        stored = {item["name"] for item in self.podman.ours("secret")} if plan.secrets else set()
        if any(kept.get(item.name) not in stored for item in plan.secrets):
            raise StartFailed("The secrets of the app are not on this computer any more. They are asked for again.", SECRETS_NEEDED)
        if self.podman.image(app["image_id"].removeprefix("sha256:")) is None:
            raise StartFailed("The finished program is not on this computer any more. Build it again.", "image_missing")
        fresh = self._create(app, plan, None, kept)
        self.journal.change_app(app["app_id"], instance_json=json.dumps(fresh))
        self._drop(instance, keep_secrets=set(kept.values()))
        if fresh["container"]:
            self.podman.run("start", fresh["container"])
        return fresh

    # --- watching

    def adopt(self) -> None:
        """After a start of the helper: running apps are taken over, others are started again."""
        found = self.podman.containers()
        for app in self.journal.apps():
            if app["desired"] != "running":
                continue
            app_id, plan, instance = app["app_id"], AppPlan.model_validate_json(app["plan_json"]), json.loads(app["instance_json"])
            self.capacity.promise(f"app:{app_id}", 0 if plan.kind == "command" else plan.limits.memory_mb)
            self._read_secrets(app_id, instance)
            names = [name for name in (instance.get("container"), instance.get("gate")) if name]
            if names and all((found.get(name) or {}).get("State") == "running" for name in names) or not names and instance.get("base"):
                if app["state"] != "running":
                    self.journal.change_app(app_id, state="running")
                self._fresh(app_id)
                self.report(self.journal.app(app_id) or app, "running")
            elif app["state"] != "waiting_to_restart":
                self.lanes.add(app_id, lambda app_id=app_id: self._restart(app_id, counted=False))

    def _read_secrets(self, app_id: str, instance: dict) -> None:
        """Only to blank the values out of logs. They stay in memory."""
        values = []
        for name in instance.get("secrets", {}).values():
            try:
                values.append(self.podman.run("secret", "inspect", "--showsecret", "--format={{.SecretData}}", name).decode("utf-8", "replace").removesuffix("\n"))
            except RuntimeError:
                continue
        self.hidden[app_id] = values

    def look(self) -> None:
        """Compares what should run with what runs. No answer from Podman changes nothing."""
        found = self.podman.containers()
        now = time.monotonic()
        for app in self.journal.apps():
            app_id = app["app_id"]
            if app["desired"] != "running" or self.lanes.busy(app_id):
                continue
            instance = json.loads(app["instance_json"])
            if app["state"] in ALIVE:
                if instance.get("container") and (found.get(instance["container"]) or {}).get("State") not in {"running", "stopping"}:
                    self.lanes.add(app_id, lambda app_id=app_id: self._ended(app_id), only_if_free=True)
                elif instance.get("gate") and (found.get(instance["gate"]) or {}).get("State") != "running":
                    self.lanes.add(app_id, lambda app_id=app_id: self._open_gate(app_id), only_if_free=True)
                elif app["restarts"] and app["state"] == "running" and now - self.well_since.get(app_id, now) >= self.settings.stable_seconds:
                    self.journal.change_app(app_id, restarts=0)

    def _open_gate(self, app_id: str) -> None:
        app = self.journal.app(app_id)
        if app and app["desired"] == "running":
            try:
                self._wake_instance(json.loads(app["instance_json"]), AppPlan.model_validate_json(app["plan_json"]))
            except PodmanFailed:
                self.journal.change_app(app_id, state="waiting_to_restart", next_start=0)
            except PodmanUnknown:
                pass

    def tick(self) -> None:
        """Starts what is due. It never waits for anything itself."""
        now = time.monotonic()
        for app in self.journal.apps():
            app_id = app["app_id"]
            if app["desired"] != "running" or self.lanes.busy(app_id):
                continue
            if app["state"] == "waiting_to_restart":
                if time.time() >= app["next_start"]:
                    self.lanes.add(app_id, lambda app_id=app_id: self._restart(app_id), only_if_free=True)
            elif app["state"] in ALIVE and now >= self.next_check.get(app_id, 0) and app_id not in self.checking:
                plan = AppPlan.model_validate_json(app["plan_json"])
                self.next_check[app_id] = now + plan.health.every_seconds
                if plan.kind == "service":
                    self.checking.add(app_id)
                    self.checks.submit(self._check, app, plan)

    def _check(self, app: dict, plan: AppPlan) -> None:
        app_id = app["app_id"]
        try:
            well, reason = healthy(self.door(json.loads(app["instance_json"])), plan.health.path, plan.port)
            if well:
                self.failures.pop(app_id, None)
                if app["state"] == "unhealthy" and self.journal.app(app_id)["state"] == "unhealthy":  # type: ignore[index]
                    self.journal.change_app(app_id, state="running", error_code="", error="")
                    self.report(app, "running")
                return
            self.failures[app_id] = self.failures.get(app_id, 0) + 1
            self.look_now.set()
            if self.failures[app_id] >= plan.health.failures:
                self.failures.pop(app_id, None)
                self.lanes.add(app_id, lambda: self._silent(app_id, reason), only_if_free=True)
        finally:
            self.checking.discard(app_id)

    def use(self, app: dict) -> tuple[int, float | None] | None:
        """Memory in MB and processor in percent of one core."""
        app_id, instance = app["app_id"], json.loads(app["instance_json"])
        if not instance.get("container"):
            return None
        if app_id not in self.groups:
            try:
                self.groups[app_id] = ((self.podman.container(instance["container"]) or {}).get("State") or {}).get("CgroupPath", "")
            except RuntimeError:
                return None
        now = cgroup_use(self.groups[app_id])
        if now is None:
            self.groups.pop(app_id, None)
            return None
        before, self.processor[app_id] = self.processor.get(app_id), (time.monotonic(), now[1])
        percent = None
        if before and self.processor[app_id][0] > before[0]:
            percent = round(max(0, now[1] - before[1]) / 10_000 / (self.processor[app_id][0] - before[0]), 1)
        return now[0] // sandbox.MEGA, percent

    def check_data(self) -> None:
        """Stops an app whose data folder grew over its limit. The data stay."""
        for app in self.journal.apps():
            plan = AppPlan.model_validate_json(app["plan_json"])
            if not plan.data_path or app["desired"] != "running":
                continue
            try:
                used = self.podman.used_mb(self.data_volume(app["app_id"]))
            except (RuntimeError, ValueError):
                continue
            if used > plan.limits.data_mb:
                self.lanes.add(app["app_id"], lambda app=app, used=used, plan=plan: self._too_much_data(app, used, plan), only_if_free=True)

    def _too_much_data(self, app: dict, used: int, plan: AppPlan) -> None:
        text = (f"The data folder holds {used} MB, more than the {plan.limits.data_mb} MB of the plan. The app was stopped and nothing was deleted. "
                "Give it more space in the plan and start it again.")
        stopped, log = self.stop(app["app_id"])
        self.journal.change_app(app["app_id"], state="failed", error_code="data_full", error=text)
        self.report(stopped or app, "failed", error_code="data_full", error=text, log=log)

    def reconcile(self, wanted: list[dict], since: float) -> None:
        """What the server wants is the truth. Only stops happen here; a start always needs an order."""
        listed = {str(item.get("app_id")): item for item in wanted}
        for app in self.journal.apps():
            app_id, item = app["app_id"], listed.get(app["app_id"])
            if app["desired"] != "running" or app["updated_at"] > since or self.lanes.busy(app_id):
                continue
            if item is None or item.get("desired") != "running":
                def end(app: dict = app) -> None:
                    now = self.journal.app(app["app_id"])
                    if now and now["updated_at"] <= since:
                        stopped, log = self.stop(app["app_id"])
                        self.report(stopped or app, "stopped", log=log)
                self.lanes.add(app_id, end, only_if_free=True)
        for app_id, item in listed.items():
            here = self.journal.app(app_id)
            if item.get("desired") != "running" or self.lanes.busy(app_id) or here is not None and (here["desired"] == "running" or here["updated_at"] > since
                                                                                                     or here["state"] in {"failed", "stopped"}):
                continue
            image = self.journal.image(app_id, str(item.get("version_id")))
            same = bool(image and image["plan_sha256"] == item.get("plan_sha256") and "sha256:" + image["image_id"].removeprefix("sha256:") == item.get("image_id"))
            if (app_id, item.get("version_id")) in self.told:
                continue
            self.told.add((app_id, item.get("version_id")))
            stub = {"app_id": app_id, "version_id": str(item.get("version_id")), "restarts": 0}
            if same:
                self.report(stub, "waiting_to_restart", error_code=SECRETS_NEEDED, error="The app is not running on this computer. It asks for a new start.")
            else:
                self.report(stub, "failed", error_code="image_missing", error="This computer does not have the finished program. Build it again.")

    def running(self) -> int:
        return sum(1 for app in self.journal.apps() if app["desired"] == "running" and app["state"] in ALIVE)

    def close(self) -> None:
        """Ends the helper only. Every app goes on."""
        self.stopping.set()
        self.lanes.close()
        self.checks.shutdown(wait=False, cancel_futures=True)
