# SPDX-License-Identifier: AGPL-3.0-or-later
"""The helper itself: small loops that never wait for each other. Start it with ``python -m apphelper``."""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import platform
import shutil
import signal
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from execution_contracts.apps import AppHelperCapabilities, AppOrder, AppPlan

from . import config, selftest
from .build import BuildFailed, Builder, Work
from .calls import Calls
from .capacity import Capacity, NoRoom
from .clean import Cleaner
from .client import Client, ServerAway, ServerRefused
from .command_jobs import CommandJobs
from .gateway import Gateway
from .journal import Journal
from .network import Networks
from .podman import LABEL_ROLE, Podman, PodmanFailed, PodmanUnknown, Stopped
from .run import ALIVE, Runner, StartFailed


TESTING = "The self-test is still running."


def say(text: str) -> None:
    print(time.strftime("%H:%M:%S ") + text, flush=True)


class Pause:
    """Waits longer after each fault in a row, up to a minute, and starts again after the first success."""

    def __init__(self, stopping: threading.Event, name: str):
        self.stopping, self.name, self.faults = stopping, name, 0

    def __call__(self, fault: Exception | None) -> None:
        if fault is None:
            if self.faults:
                say(f"{self.name}: works again.")
            self.faults = 0
            return
        self.faults += 1
        if self.faults in {1, 10, 100}:
            say(f"{self.name}: {fault}")
        self.stopping.wait(max(getattr(fault, "pause", 0), min(60, 2 ** min(self.faults - 1, 6))))


@dataclass
class Active:
    """An order that is being carried out."""

    order: AppOrder
    lease_id: str
    until: float
    cancelled: threading.Event = field(default_factory=threading.Event)


class Helper:
    def __init__(self, settings: config.Settings):
        if platform.system() != "Linux" or os.geteuid() == 0:
            raise config.SettingError("The app helper runs on Linux or in WSL, as an ordinary user and not as administrator.")
        self.settings = settings
        root = settings.root
        config.own_folder(root)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        root.chmod(0o700)  # Everything below, also the doors of the apps, is closed for other users.
        self.lock_file = self._alone(root)
        os.chdir(root)  # An update replaces the folder of the program, and nothing may depend on it then.
        self.platform = {"x86_64": "linux/amd64", "aarch64": "linux/arm64"}.get(platform.machine(), "linux/amd64")
        self.journal = Journal(root)
        self.stopping = threading.Event()
        self.report_now = threading.Event()
        self.podman = Podman(settings.podman, helper=self.journal.mark(), timeout=settings.podman_seconds)
        self.networks = Networks(self.podman, settings, root / "programs")
        self.capacity = Capacity(settings, root)
        self.client = Client(settings.api_url, settings.token)
        self.proof = selftest.Proof(problems=[TESTING])
        self.runner = Runner(self.podman, self.networks, self.journal, self.capacity, settings, root, wake=self.report_now.set)
        self.builder = Builder(self.podman, self.networks, self.client, self.journal, self.capacity, settings, root / "builds", self.platform)
        self.jobs = CommandJobs(self.podman, self.networks, self.runner, self.journal, self.capacity, settings, root / "jobs")
        self.calls = Calls(self.client, self.journal, self.runner, self.builder, self.jobs, settings.max_calls)
        self.gateway = Gateway(settings, self.journal, self._door, self.client.ticket)
        self.cleaner = Cleaner(self.podman, self.journal, self.runner, settings, self._busy)
        self.building = ThreadPoolExecutor(settings.max_builds, thread_name_prefix="build")
        self.active: dict[str, Active] = {}
        self.active_lock = threading.Lock()
        self.keep_images: dict[str, list[str]] = {}
        self.open_base = ""
        self.testing = False
        self.told_capabilities = threading.Event()

    @staticmethod
    def _alone(root: Path):
        import fcntl
        handle = open(root / "helper.lock", "a+", encoding="utf-8")
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise config.SettingError("The app helper already runs with this data folder.") from None
        return handle

    def _busy(self) -> list[str]:
        prefix = self.settings.name_prefix
        with self.active_lock:
            names = [f"{prefix}-b-{item.order.order_id[4:16]}" for item in self.active.values() if item.order.action == "build"]
        names += [f"{prefix}-t-"] if self.testing else []
        names += [f"{prefix}-j-{job.id[:12]}" for job in list(self.jobs.jobs.values()) if job.status in {"queued", "running"} or job.id in self.jobs.cancelled]
        return names

    def _door(self, slug: str) -> tuple[str, str]:
        app = self.journal.by_slug(slug)
        if app is None:
            return "", "This computer does not run an app with this name."
        if app["desired"] != "running" or app["state"] not in ALIVE:
            return "", "Start it in the dashboard under Apps."
        if AppPlan.model_validate_json(app["plan_json"]).kind != "service":
            return "", "This app has no pages."
        return str(self.runner.door(json.loads(app["instance_json"]))), ""

    # --- orders

    def orders(self) -> None:
        pause = Pause(self.stopping, "Orders")
        while not self.stopping.is_set():
            if not self.proof.good or not self.told_capabilities.is_set():
                self.stopping.wait(1)
                continue
            try:
                claimed = self.client.claim_order(self.settings.wait_seconds)
                pause(None)
                if claimed:
                    self.take(*claimed)
                elif not self.settings.wait_seconds:
                    self.stopping.wait(2)
            except (ServerAway, ServerRefused, ValueError) as exc:
                pause(exc)

    def take(self, order: AppOrder, lease_id: str, until: float) -> None:
        with self.active_lock:
            known = self.active.get(order.order_id)
            if known:  # The server gave the same work again after a pause in the connection.
                known.lease_id, known.until = lease_id, until
                return
            item = Active(order, lease_id, until)
            self.active[order.order_id] = item
            if order.action in {"stop", "remove"}:
                # A build of an app that is stopped or removed is of no use any more.
                for other in self.active.values():
                    if other.order.app_id == order.app_id and other is not item and (order.action == "remove" or other.order.action in {"start", "restart"}):
                        other.cancelled.set()
        say(f"{order.action} {order.slug} ({order.version_id})")
        if order.action == "build":
            self.building.submit(self._order, item, self._build)
        else:
            work = {"start": self._start, "restart": self._start, "stop": self._stop, "remove": self._remove}[order.action]
            self.runner.lanes.add(order.app_id, lambda: self._order(item, work))

    def _order(self, item: Active, work: Callable[[Active], None]) -> None:
        order = item.order
        stub = {"app_id": order.app_id, "version_id": order.version_id, "restarts": 0}
        try:
            work(item)
            return
        except (BuildFailed, StartFailed, NoRoom, Stopped) as exc:
            text, code, log = str(exc), exc.code, getattr(exc, "log", "")
        except PodmanUnknown:
            text, code, log = "Podman on this computer does not answer. Try again in a few minutes.", "podman_silent", ""
        except PodmanFailed as exc:
            text, code, log = f"Podman reported a problem: {exc}", "podman_failed", ""
        except (ServerAway, ServerRefused) as exc:
            text, code, log = str(exc), "server_not_reached", ""
        except Exception as exc:  # noqa: BLE001 - one order must never stop the helper
            traceback.print_exc()
            text, code, log = f"The app helper made a mistake: {type(exc).__name__}. Its own log says more.", "helper_fault", ""
        finally:
            with self.active_lock:
                self.active.pop(order.order_id, None)
        say(f"{order.action} {order.slug}: {code}. {text[:300]}")
        self._report_order(stub, item, "failed", error_code=code, error=text, log=log or getattr(item, "log", ""))
        now = self.runner.journal.app(order.app_id)
        if order.action in {"start", "restart"} and now and now["version_id"] != order.version_id and now["state"] in ALIVE:
            self.runner.report(now, now["state"])  # The old version goes on.

    def _report_order(self, app: dict, item: Active, state: str, **values) -> None:
        self.runner.report(app, state, lease_id=item.lease_id, order_id=item.order.order_id, version_id=item.order.version_id, **values)

    def _build(self, item: Active) -> None:
        order = item.order
        stub = {"app_id": order.app_id, "version_id": order.version_id, "restarts": 0}
        work = Work(order, item.lease_id, lambda step, log: self._report_order(stub, item, "building", step=step, log=log), item.cancelled)
        try:
            built = self.builder.build(work)
        except BaseException:
            item.log = work.log.text()  # type: ignore[attr-defined]
            raise
        self._report_order(stub, item, "built", image_id=built.image_id, help_text=built.help_text, log=work.log.text())

    def _start(self, item: Active) -> None:
        order = item.order
        stub = {"app_id": order.app_id, "version_id": order.version_id, "restarts": 0}
        if item.cancelled.is_set():
            raise Stopped("The start was cancelled.")
        self._report_order(stub, item, "starting")
        values = self.client.secrets(order.order_id, item.lease_id) if order.plan.secrets else {}
        app = self.runner.start(order, values, item.cancelled)
        self._report_order(app, item, "running", use=self.runner.use(app))

    def _stop(self, item: Active) -> None:
        app, log = self.runner.stop(item.order.app_id)
        self._report_order(app or {"app_id": item.order.app_id, "version_id": item.order.version_id}, item, "stopped", log=log)

    def _remove(self, item: Active) -> None:
        order = item.order
        self.jobs.forget_app(order.app_id)
        self.journal.drop_sessions(order.slug)
        self.runner.remove(order.app_id, remove_data=order.remove_data)
        self._report_order({"app_id": order.app_id, "version_id": order.version_id}, item, "removed")

    def leases(self) -> None:
        """Tells the server that the work goes on, and learns when it was taken back."""
        while not self.stopping.wait(2):
            with self.active_lock:
                items = list(self.active.values())
            for item in items:
                due = getattr(item, "due", 0)
                if time.time() < due:
                    continue
                item.due = time.time() + max(3, min(20, (item.until - time.time()) / 3))  # type: ignore[attr-defined]
                try:
                    active, until = self.client.renew(item.order.order_id, item.lease_id)
                except ServerAway:
                    continue  # The work goes on; the server may only be restarting.
                except ServerRefused:
                    active, until = False, 0
                if active:
                    item.until = until
                elif not item.cancelled.is_set():
                    with self.active_lock:
                        still = self.active.get(item.order.order_id) is item
                    if still:
                        say(f"{item.order.action} {item.order.slug}: taken back by the server.")
                        item.cancelled.set()

    # --- what the server is told

    def reports(self) -> None:
        pause = Pause(self.stopping, "Reports")
        while not self.stopping.is_set():
            self.report_now.wait(5)
            self.report_now.clear()
            while (rows := self.journal.reports()) and not self.stopping.is_set():
                try:
                    self.client.report([json.loads(row["report_json"]) for row in rows], rows[0]["lease_id"])
                    pause(None)
                except ServerAway as exc:
                    pause(exc)
                    continue
                except ServerRefused as exc:
                    say(f"The server did not take {len(rows)} reports: {exc}")
                    if exc.status in {401, 403}:
                        self.stopping.wait(30)
                self.journal.drop_reports([row["id"] for row in rows])

    def pulse(self) -> None:
        """Every running app reports now and then, with what it uses."""
        while not self.stopping.wait(self.settings.report_seconds):
            for app in self.journal.apps():
                if app["desired"] == "running" and app["state"] in ALIVE and not self.runner.lanes.busy(app["app_id"]):
                    self.runner.report(app, app["state"], error_code=app["error_code"], error=app["error"], use=self.runner.use(app))

    def capabilities(self) -> AppHelperCapabilities:
        return AppHelperCapabilities(
            helper_id=self.settings.id, observed_at=time.time(), platform=self.platform, rootless=self.proof.rootless,
            limits_enforced=self.proof.limits_enforced, network_closed=self.proof.network_closed, allow_list_works=self.proof.allow_list_works,
            max_apps=self.settings.max_apps, running_apps=self.runner.running(), memory_mb=self.capacity.memory_mb,
            memory_used_mb=self.capacity.used_mb, cpu_millis=self.capacity.cpu_millis, disk_free_mb=self.capacity.disk_free_mb(),
            open_base=self.open_base, problems=self.proof.problems)

    def announce(self) -> None:
        """Proves the rules, tells the server, and repeats the proof while something is wrong."""
        pause = Pause(self.stopping, "Server")
        tested = 0.0
        try:
            self.client.capabilities(self.capabilities())  # So the dashboard shows the computer at once.
        except (ServerAway, ServerRefused):
            pass
        while not self.stopping.is_set():
            if not self.proof.good and time.monotonic() - tested >= (self.settings.self_test_retry_seconds if tested else 0):
                self.testing = True
                try:
                    self.proof = selftest.run(self.podman, self.networks, self.settings)
                finally:
                    self.testing = False
                self.runner.init = self.proof.init
                tested = time.monotonic()
                say("Self-test passed." if self.proof.good else "This computer cannot run apps yet: " + " ".join(self.proof.problems))
            try:
                self.client.capabilities(self.capabilities())
                self.told_capabilities.set()
                pause(None)
            except (ServerAway, ServerRefused) as exc:
                pause(exc)
                continue
            self.stopping.wait(min(30, self.settings.report_seconds))

    def wanted(self) -> None:
        """The server is the truth when it can be reached. Without an answer nothing changes."""
        pause = Pause(self.stopping, "Wanted apps")
        while not self.stopping.is_set():
            since = time.time()
            try:
                rows, gone = self.client.wanted(self.journal.visitors())
                pause(None)
            except (ServerAway, ServerRefused) as exc:
                pause(exc)
                continue
            self._visitors(rows, gone)
            self.keep_images = {str(row.get("app_id")): [str(value) for value in row.get("keep_images", [])] for row in rows}
            with self.active_lock:
                working = {item.order.app_id for item in self.active.values()}
            # The answer may be older than an order that arrived meanwhile, so apps with work are left alone.
            self.runner.reconcile([row for row in rows if row.get("app_id") not in working], since - 5) if not working else None
            self.stopping.wait(self.settings.wanted_seconds)

    def _visitors(self, rows: list[dict], gone: list[str]) -> None:
        """Browsers stay signed in only while the app is open for their people. An older server does not say who that is."""
        for row in rows:
            if row.get("open_mode") and row.get("slug"):
                self.gateway.set_mode(str(row.get("app_id")), str(row["slug"]), str(row["open_mode"]))
        for person in gone:
            self.journal.drop_visitor(person)
        self.gateway.look_again()

    # --- watching

    def watch(self) -> None:
        """Looks at the containers when something happens, and now and then in any case."""
        while not self.stopping.is_set():
            self.runner.look_now.wait(self.settings.check_seconds)
            self.runner.look_now.clear()
            if self.stopping.is_set():
                return
            try:
                self.runner.look()
            except PodmanUnknown as exc:
                say(f"{exc} Nothing was changed.")
            except (PodmanFailed, ValueError, KeyError) as exc:
                say(f"The containers could not be listed: {str(exc)[:200]}")
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def events(self) -> None:
        """Podman says at once when a container ends, so a restart does not wait for the next look."""
        while not self.stopping.is_set():
            try:
                # All events are read and sorted here. So the process of a helper that was killed ends with the next event of any container.
                self.podman.stream(["events", "--stream", "--format={{.Status}} {{.Name}}", "--since=0s", "--filter=type=container"],
                                   sink=self._event, timeout=10**9, watch=self._still)
            except (Stopped, OSError):
                pass
            self.stopping.wait(10)

    def _event(self, chunk: bytes) -> None:
        if f"died {self.settings.name_prefix}-".encode() in chunk:
            self.runner.look_now.set()

    def _still(self) -> None:
        if self.stopping.is_set():
            raise Stopped("The helper ends.")

    def ticks(self) -> None:
        while not self.stopping.wait(0.5):
            try:
                self.runner.tick()
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def data(self) -> None:
        while not self.stopping.wait(self.settings.data_check_seconds):
            self.runner.check_data()

    def cleaning(self) -> None:
        self.stopping.wait(30)
        while not self.stopping.is_set():
            try:
                self.jobs.sweep()
                self.cleaner.sweep(wanted=self.keep_images)
            except (RuntimeError, OSError, ValueError, KeyError) as exc:
                say(f"Cleaning up stopped early: {str(exc)[:200]}")
            self.stopping.wait(self.settings.clean_seconds)

    # --- life

    def run(self) -> None:
        for number in (signal.SIGTERM, signal.SIGINT):
            signal.signal(number, lambda *_: self.stopping.set())
        if self.settings.open_port:
            try:
                self.gateway.listen()
                self.open_base = self.settings.open_address
                say(f"Apps open at {self.settings.open_scheme}://<name>.{self.open_base}")
            except OSError as exc:
                say(f"Apps cannot be opened in the browser, because port {self.settings.open_port} is not free ({exc.strerror}). "
                    "Choose another one with LYNEWRIGHT_APP_HELPER_OPEN_PORT.")
        while not self.stopping.is_set():
            try:
                self.runner.adopt()
                break
            except (PodmanUnknown, PodmanFailed, ValueError) as exc:
                say(f"The running apps cannot be seen yet: {exc}")
                self.stopping.wait(10)
        loops = [self.announce, self.orders, self.leases, self.reports, self.pulse, self.wanted, self.watch, self.events, self.ticks, self.data, self.cleaning,
                 lambda: self.calls.loop(self.stopping, self.settings.wait_seconds, Pause(self.stopping, "Calls"))]
        if self.open_base:
            loops.append(lambda: self.gateway.loop(self.stopping))
        threads = [threading.Thread(target=self._guard, args=(loop,), daemon=True) for loop in loops]
        for thread in threads:
            thread.start()
        while not self.stopping.wait(1):
            pass
        say("The helper ends. Running apps go on.")
        self.close()

    def _guard(self, loop: Callable[[], None]) -> None:
        """A loop that breaks is started again; the others do not notice."""
        while not self.stopping.is_set():
            try:
                loop()
                return
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                self.stopping.wait(5)

    def close(self) -> None:
        with self.active_lock:
            for item in self.active.values():
                item.cancelled.set()
        self.runner.close()
        self.calls.close()
        self.jobs.close()
        self.building.shutdown(wait=False, cancel_futures=True)
        until = time.monotonic() + 10
        while (self.active or self.podman.long) and time.monotonic() < until:
            time.sleep(0.2)


OWN_FILES = ("helper.sqlite3-wal", "helper.sqlite3-shm", "helper.lock", "oom")
OWN_FOLDERS = ("programs", "doors", "jobs", "builds")


def remove_everything(settings: config.Settings, *, data: bool) -> bool:
    """For uninstalling: removes what this helper made, and the data only when asked. False when no helper worked in the folder."""
    if not (settings.root / config.MARK).is_file():
        return False
    journal = Journal(settings.root)
    podman = Podman(settings.podman, helper=journal.mark(), timeout=settings.podman_seconds)
    for name in podman.containers():
        podman.remove_container(name)
    for item in podman.ours("secret"):
        podman.remove_secret(item["name"])
    for item in podman.ours("network"):
        podman.remove_network(item["name"])
    for item in podman.ours("volume"):
        if data or item["labels"].get(LABEL_ROLE) != "data":
            podman.remove_volume(item["name"])
    for item in podman.ours("image"):
        podman.remove_image(str(item["name"]))
    journal.close()
    if data and not remove_own_files(settings.root):
        left = " ".join(str(settings.root / name) for name in OWN_FOLDERS if os.path.lexists(settings.root / name))
        raise config.SettingError(f"Some files of the app helper could not be removed. Run this, then try again: podman unshare rm -r {left}")
    return True


def remove_own_files(root: Path) -> bool:
    """Only what the helper writes itself, and only in its own folder. The mark goes last, and only when the rest is gone, so this can be done again."""
    if not (root / config.MARK).is_file():
        return True
    for name in OWN_FOLDERS:
        shutil.rmtree(root / name, ignore_errors=True)
    if any(os.path.lexists(root / name) for name in OWN_FOLDERS):
        return False
    for name in (*OWN_FILES, config.MARK):
        (root / name).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        root.rmdir()  # Works only when nothing else is in it.
    return True


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="apphelper", description="Builds and runs approved Lynewright apps on this computer.")
    parser.add_argument("action", nargs="?", default="run", choices=["run", "check", "remove"],
                        help="run (usual), check (only the self-test), remove (everything the helper made)")
    parser.add_argument("--settings", help="a file with NAME=value lines")
    parser.add_argument("--with-data", action="store_true", help="with remove: also the data of the apps")
    chosen = parser.parse_args(arguments)
    try:
        values = dict(os.environ)
        if chosen.settings:
            values = {**config.read_file(Path(chosen.settings)), **values}
        settings = config.load(values, need_server=chosen.action == "run")
        # The token stays in this process and is not handed to anything that is started from here.
        for name in list(os.environ):
            if name.startswith(config.PREFIX):
                del os.environ[name]
        if chosen.action == "run":
            Helper(settings).run()
            os._exit(0)  # Threads that wait for the server or for a program do not hold up the end.
        if chosen.action == "remove":
            if not remove_everything(settings, data=chosen.with_data):
                print(f"No app helper has worked in {settings.root}, so nothing was removed there.")
                return 0
            print("Everything the app helper made was removed." + ("" if chosen.with_data else " The data of the apps was kept."))
            return 0
        config.own_folder(settings.root)
        settings.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        journal = Journal(settings.root)
        podman = Podman(settings.podman, helper=journal.mark(), timeout=settings.podman_seconds)
        proof = selftest.run(podman, Networks(podman, settings, settings.root / "programs"), settings)
        print("This computer can run apps." if proof.good else "This computer cannot run apps yet:\n- " + "\n- ".join(proof.problems))
        return 0 if proof.good else 1
    except config.SettingError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(f"{exc.filename or exc} was not found. Is Podman installed?", file=sys.stderr)
        return 2
