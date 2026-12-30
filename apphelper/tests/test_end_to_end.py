# SPDX-License-Identifier: AGPL-3.0-or-later
"""The whole way with real containers: from a source to an answered request, and everything that must not work.

Needs Linux with rootless Podman 4.9 and an internet connection; it is skipped elsewhere. The tests share
one helper and run in order. See README.md.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from apphelper.main import TESTING

from .fake_server import HELPER, TOKEN, FakeServer
from .sample_apps import NODE_WEB, PYTHON, SHOUT, SHOUT_COMMAND, TRY_NETWORK, WEB, command_plan, node_plan, step, web_plan

pytestmark = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("podman") or os.geteuid() == 0,  # type: ignore[attr-defined]
                                reason="needs Linux and rootless Podman")
ROOT = Path(__file__).resolve().parents[2]
SECRET = "Sup3r-secret/value+with=signs"
PREFIX = "lwapp"


def podman(*words: str) -> str:
    return subprocess.run(["podman", *words], capture_output=True, text=True, timeout=120, check=False).stdout.strip()


def eventually(test, seconds: float) -> None:
    end = time.monotonic() + seconds
    while not test():
        assert time.monotonic() < end, f"not seen in {seconds:g} seconds"
        time.sleep(0.3)


class World:
    def __init__(self, folder: Path):
        self.folder, self.server = folder, FakeServer()
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        self.process: subprocess.Popen | None = None
        self.log = folder / "helper.log"

    def start(self, **settings: str) -> None:
        values = {"API_URL": self.server.url, "TOKEN": TOKEN, "ID": HELPER, "DATA_DIR": str(self.folder / "data"), "OPEN_PORT": str(self.port), "NAME_PREFIX": PREFIX,
                  "DISK_RESERVE_MB": "500", "CHECK_SECONDS": "5", "DATA_CHECK_SECONDS": "3", "REPORT_SECONDS": "5", "WANTED_SECONDS": "3", "STOP_SECONDS": "2",
                  "JOB_KEEP_SECONDS": "60", "CLEAN_SECONDS": "15", "WAIT_SECONDS": "10", **settings}
        self.server.capabilities = None
        self.process = subprocess.Popen(
            [sys.executable, "-m", "apphelper"], cwd=ROOT, stdout=self.log.open("a"), stderr=subprocess.STDOUT, start_new_session=True,
            env={**os.environ, "PYTHONPATH": f"{ROOT}:{ROOT / 'packages' / 'execution-contracts'}", **{f"LYNEWRIGHT_APP_HELPER_{name}": value for name, value in values.items()}})

    def ready(self) -> None:
        found = self.server.until(lambda: self.server.capabilities and (self.server.capabilities.ready or self.server.capabilities.problems != [TESTING])
                                  and self.server.capabilities, 300, "ready")
        assert found.ready, found.problems

    def stop(self, how: int = signal.SIGTERM) -> None:
        if self.process:
            self.process.send_signal(how)
            self.process.wait(30)
            self.process = None

    def container(self, app: dict) -> str:
        return podman("ps", "--all", f"--filter=label=lynewright.app-id={app['app_id']}", "--filter=label=lynewright.app-role=app", "--format={{.ID}} {{.State}}")

    def ask(self, app: dict, path: str, **more):
        answer, body = self.server.call(app, path, **more)
        assert answer.status == 200, (answer, body)
        return json.loads(body)


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    made = World(tmp_path_factory.mktemp("apps"))
    began = time.monotonic()
    made.start()
    try:
        made.ready()
        print(f"\nSelf-test and start: {time.monotonic() - began:.1f} s")
        yield made
    finally:
        made.stop()
        made.server.close()
        subprocess.run([sys.executable, "-m", "apphelper", "remove", "--with-data"], cwd=ROOT, check=False, env={
            **os.environ, "PYTHONPATH": f"{ROOT}:{ROOT / 'packages' / 'execution-contracts'}", "LYNEWRIGHT_APP_HELPER_DATA_DIR": str(made.folder / "data"),
            "LYNEWRIGHT_APP_HELPER_NAME_PREFIX": PREFIX})


@pytest.fixture(scope="module")
def web(world):
    """A Python app: downloads a package, tries the network in the build, and starts with a secret and one listed host."""
    plan = web_plan(
        fetch=[step("python", "-m", "pip", "download", "--no-deps", "--dest", "packages", "six")], build_hosts=["pypi.org", "files.pythonhosted.org"],
        build=[step("python", "try_network.py")], hosts=["pypi.org"], secrets=[{"name": "APP_TOKEN", "credential_ref": "token"}])
    app = world.server.app("web-one", {"main.py": WEB, "try_network.py": TRY_NETWORK}, plan, {"APP_TOKEN": SECRET})
    began = time.monotonic()
    built = world.server.build(app)
    assert built.state == "built", built
    print(f"\nPython app built: {time.monotonic() - began:.1f} s")
    began = time.monotonic()
    assert world.server.start(app).state == "running"
    print(f"Python app started: {time.monotonic() - began:.1f} s")
    app["build_log"] = built.log_tail
    return app


@pytest.fixture(scope="module")
def other(world, web):
    """A Node app, built while the first one answers. The slow build must not delay the calls."""
    app = world.server.app("node-app", {"server.js": NODE_WEB}, node_plan())
    order = world.server.order(app, "build")
    times = []
    while not any(item.order_id == order and item.state in {"built", "failed"} for item in world.server.reports):
        began = time.monotonic()
        world.ask(web, "/")
        times.append(time.monotonic() - began)
        time.sleep(0.1)
    built = world.server.result(order, {"built", "failed"}, 200)
    assert built.state == "built", built
    app["image_id"] = built.image_id
    print(f"\nCalls during a build: {len(times)}, slowest {max(times) * 1000:.0f} ms, middle {sorted(times)[len(times) // 2] * 1000:.0f} ms")
    assert max(times) < 3
    assert world.server.start(app).state == "running"
    return app


def test_a_python_app_answers(world, web):
    found = world.ask(web, "/")
    assert found["hello"] == "one" and found["user"] == 10001 and found["cwd"] == "/app" and "main.py" in found["files"]


def test_the_build_has_no_network_and_the_download_has_only_its_hosts(world, web):
    assert world.ask(web, "/built") == {"network_in_build": "closed", "package": True}
    assert "The network in the build is closed" in web["build_log"]
    app = world.server.app("wrong-host", {"main.py": WEB}, web_plan(
        fetch=[step("python", "-c", "import urllib.request; urllib.request.urlopen('https://example.org/', timeout=20)")], build_hosts=["pypi.org"]))
    built = world.server.build(app)
    assert built.state == "failed" and built.error_code == "host_not_allowed" and "example.org" in built.error


def test_a_node_app_answers(world, other):
    found = world.ask(other, "/x?y=1")
    assert found["hello"] == "from node" and found["path"] == "/x?y=1"


def test_an_app_reaches_nothing_but_its_listed_host(world, web, other):
    networks = json.loads(podman("inspect", "--format={{json .NetworkSettings.Networks}}", world.container(other).split()[0]))
    neighbour = next(iter(networks.values()))["IPAddress"]
    own = subprocess.run(["hostname", "-I"], capture_output=True, text=True, check=False).stdout.split()
    for host, port in [("1.1.1.1", 443), ("127.0.0.1", world.server.port), ("10.0.2.2", world.server.port), (neighbour, 8080), ("169.254.169.254", 80),
                       *[(address, world.server.port) for address in own if "." in address]]:
        assert world.ask(web, f"/reach?host={host}&port={port}").startswith("closed"), host
    assert world.ask(web, "/reach?host=pypi.org&port=443").startswith("closed")  # Not directly, and names are unknown.
    assert world.ask(web, "/get?url=https://pypi.org/simple/six/")["status"] == 200
    for refused in ("https://example.org/", f"http://{neighbour}:8080/", "http://169.254.169.254/", f"http://127.0.0.1:{world.server.port}/"):
        assert "403" in world.ask(web, f"/get?url={refused}")["error"] or refused.startswith("http://127."), refused
    # The second app has no listed host, so its gate is not even in the outside network.
    assert len(json.loads(podman("inspect", "--format={{json .NetworkSettings.Networks}}", world.container(other).split()[0]))) == 1


def test_an_app_writes_only_where_it_may(world, web):
    assert world.ask(web, "/write") == {"/app/x": False, "/etc/x": False, "/tmp/x": True, "/data/x": False}


def test_processes_can_share_memory_within_the_limit(world, web):
    found = world.ask(web, "/shared")
    assert found["lock"] and found["full"] and found["size"] <= 64 and found["grown"] >= 55, found


def test_secrets_stay_out_of_logs_processes_and_files(world, web):
    answer, body = world.server.call(web, action="logs", lines=500)
    text = body.decode()
    assert answer.status == 200 and "starting with [hidden]" in text and SECRET not in text
    assert SECRET not in subprocess.run(["ps", "-eo", "args"], capture_output=True, text=True, check=False).stdout
    for path in (world.folder / "data").glob("*sqlite3*"):
        assert SECRET.encode() not in path.read_bytes()
    assert SECRET not in world.log.read_text() and all(SECRET not in item.model_dump_json() for item in world.server.reports)


def test_large_requests_and_answers(world, web):
    body = os.urandom(3_000_000)
    answer, content = world.server.call(web, "/", method="POST", body=body)
    assert json.loads(content) == {"bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    answer, content = world.server.call(web, "/large?bytes=5000000")
    assert answer.status == 200 and content == b"y" * 5_000_000


def test_slow_calls_do_not_block_other_apps(world, web, other):
    slow = [threading.Thread(target=world.server.call, args=(web, "/slow?seconds=6"), daemon=True) for _ in range(6)]
    for thread in slow:
        thread.start()
    time.sleep(0.5)
    began = time.monotonic()
    world.ask(other, "/")
    took = time.monotonic() - began
    print(f"\nA call to another app beside six slow ones: {took * 1000:.0f} ms")
    assert took < 2
    for thread in slow:
        thread.join(30)


def test_a_memory_hog_is_stopped_alone(world, web, other):
    before, mark = world.container(other), len(world.server.reports)
    world.server.call(web, "/hog")
    report = world.server.until(lambda: next((item for item in world.server.reports[mark:] if item.app_id == web["app_id"] and item.state == "waiting_to_restart"), None), 30)
    assert report.error_code == "memory_over" and "128 MB" in report.error
    assert world.ask(other, "/")["hello"] == "from node" and world.container(other) == before
    world.server.until(lambda: any(item.app_id == web["app_id"] and item.state == "running" and item.observed_at > report.observed_at
                                   for item in world.server.reports[mark:]), 60)


def test_a_crash_leads_to_restarts_with_growing_pauses(world, web):
    pauses = []
    for _ in range(2):
        mark = len(world.server.reports)
        assert world.server.call(web, "/crash")[0].error_code == "app_answer_broken"
        down = world.server.until(lambda: next((item for item in world.server.reports[mark:] if item.app_id == web["app_id"] and item.state == "waiting_to_restart"), None), 30)
        up = world.server.until(lambda: next((item for item in world.server.reports[mark:] if item.app_id == web["app_id"] and item.state == "running" and item.observed_at > down.observed_at), None), 60)
        assert down.error_code == "program_ended" and "code 3" in down.error and SECRET not in down.log_tail and "crash with [hidden]" in down.log_tail
        pauses.append(up.observed_at - down.observed_at)
    print(f"\nPauses after two crashes: {', '.join(f'{value:.1f} s' for value in pauses)}")
    assert 4 <= pauses[0] < 24 and 8 <= pauses[1] < 28  # The memory hog was the first fault: 2 s, then 4 s, then 8 s.


def test_a_bad_version_leaves_the_old_one_alone(world, web):
    good = dict(web)
    before = world.container(web)
    for text, code in ((WEB.replace('VERSION = "one"', "raise SystemExit(5)"), "program_ended"),
                       (WEB.replace('if path == "/":', 'if path == "/": self.answer("broken", 500)\n        elif path == "/old":'), "not_healthy")):
        world.server.version(web, {"main.py": text}, web_plan(health={"path": "/", "every_seconds": 5, "start_seconds": 6}))
        assert world.server.build(web).state == "built"
        report = world.server.start(web)
        assert report.state == "failed" and report.error_code == code, report
        assert world.container(web) == before and world.ask(web, "/")["hello"] == "one"
    world.server.version(web, {"main.py": WEB.replace('VERSION = "one"', 'VERSION = "two"')}, good["plan"].model_copy(update={"fetch": [], "build": []}))
    assert world.server.build(web).state == "built"
    failed, done = [], threading.Event()

    def visit() -> None:
        while not done.is_set():
            answer, _body = world.server.call(web, "/")
            if answer.status != 200:
                failed.append(answer)
            time.sleep(0.05)

    visitor = threading.Thread(target=visit, daemon=True)
    visitor.start()
    assert world.server.start(web).state == "running"
    done.set()
    visitor.join(20)
    assert world.ask(web, "/")["hello"] == "two" and world.container(web) != before and not failed


def test_a_command_program_works_with_files(world):
    app = world.server.app("shout", {"shout.py": SHOUT}, command_plan(secrets=[{"name": "APP_TOKEN", "credential_ref": "token"}]), {"APP_TOKEN": SECRET})
    built = world.server.build(app)
    assert built.state == "built" and "--output" in built.help_text and "Writes a text in capitals." in built.help_text
    assert world.server.start(app).state == "running"
    commands = [SHOUT_COMMAND]
    document = world.ask(app, "/openapi.json", commands=commands)
    assert "/jobs/shout" in document["paths"]

    def submit(args: str, name: str = "in.txt", text: bytes = b"good morning") -> tuple[int, dict]:
        body = (b"--b\r\nContent-Disposition: form-data; name=\"args\"\r\n\r\n" + args.encode() + b"\r\n--b\r\nContent-Disposition: form-data; name=\"file\"; filename=\""
                + name.encode() + b"\"\r\nContent-Type: text/plain\r\n\r\n" + text + b"\r\n--b--\r\n")
        answer, content = world.server.call(app, "/jobs/shout", method="POST", commands=commands, body=body, headers={"content-type": "multipart/form-data; boundary=b"})
        return answer.status, json.loads(content)

    def finished(job: str) -> dict:
        end = time.monotonic() + 40
        while (state := world.ask(app, f"/jobs/{job}", commands=commands))["status"] in {"queued", "running"} and time.monotonic() < end:
            time.sleep(0.2)
        return state

    began = time.monotonic()
    status, job = submit('{"times": 2}')
    assert status == 202
    state = finished(job["job_id"])
    print(f"\nA job of a command program: {time.monotonic() - began:.1f} s")
    assert state["status"] == "done" and state["outputs"] == ["result.txt"] and state["progress"] == ["stdout: working with [hidden]"], state
    _answer, content = world.server.call(app, f"/jobs/{job['job_id']}/files/result.txt", commands=commands)
    assert content == b"GOOD MORNINGGOOD MORNING"
    for args, name in (('{"times": 9}', "in.txt"), ('{"other": 1}', "in.txt"), ("{}", "../in.txt"), ("{}", "in.exe")):
        assert submit(args, name)[0] == 422, (args, name)
    status, job = submit('{"wait": 50}')
    state = finished(job["job_id"])
    assert state["status"] == "failed" and "20 seconds" in state["error"]
    eventually(lambda: podman("ps", "--all", "--quiet", "--filter=label=lynewright.app-role=job") == "", 20)
    answer, content = world.server.call(app, action="help", words=["--help"])
    assert b"how often" in content


def open_page(world, slug: str, path: str = "/", headers: str = "", method: str = "GET") -> tuple[str, bytes]:
    with socket.create_connection(("127.0.0.1", world.port), 30) as browser:
        browser.sendall(f"{method} {path} HTTP/1.1\r\nHost: {slug}.localhost:{world.port}\r\n{headers}\r\n".encode())
        data = b""
        while chunk := browser.recv(65_536):
            data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    return head.decode(), body


def test_a_private_app_opens_only_with_a_ticket(world, web, other):
    assert world.server.capabilities.open_base == f"localhost:{world.port}"
    assert open_page(world, "web-one")[0].startswith("HTTP/1.1 401")
    assert open_page(world, "web-one", "/?lynewright_ticket=wrong")[0].startswith("HTTP/1.1 403")
    assert open_page(world, "unknown-app")[0].startswith("HTTP/1.1 401")
    world.server.tickets["good"] = "web-one"
    head, _ = open_page(world, "web-one", "/?a=1&lynewright_ticket=good")
    cookie = next(line for line in head.split("\r\n") if line.startswith("Set-Cookie")).split(": ", 1)[1]
    assert head.startswith("HTTP/1.1 303") and "Location: /?a=1" in head and "HttpOnly" in cookie and "SameSite=Lax" in cookie and "Domain" not in cookie
    assert open_page(world, "web-one", "/?lynewright_ticket=good")[0].startswith("HTTP/1.1 403")  # Only once.
    session = f"Cookie: mine=1; {cookie.split(';')[0]}\r\n"
    head, body = open_page(world, "web-one", "/", session)
    assert head.startswith("HTTP/1.1 200") and json.loads(body)["cookie"] == "mine=1"  # The app never sees our cookie.
    assert open_page(world, "web-one", "/", session + "Origin: http://node-app.localhost\r\n")[0].startswith("HTTP/1.1 403")
    assert open_page(world, "node-app", "/", session)[0].startswith("HTTP/1.1 401")  # Good for one app only.
    head, body = open_page(world, "web-one", "/stream", session)
    assert body.count(b"data:") == 3 and "own=1; Path=/" in head and "Domain" not in head
    # Everybody signs in again when the setting changed, or when the person was removed.
    world.server.modes["web-one"] = "private"
    time.sleep(4)
    assert open_page(world, "web-one", "/", session)[0].startswith("HTTP/1.1 200")
    world.server.gone.add("user:7")
    eventually(lambda: open_page(world, "web-one", "/", session)[0].startswith("HTTP/1.1 401"), 15)
    world.server.gone.clear()
    world.server.tickets["again"] = "web-one"
    head, _ = open_page(world, "web-one", "/?lynewright_ticket=again")
    session = f"Cookie: {next(line for line in head.split(chr(13)) if 'Set-Cookie' in line).split(': ', 1)[1].split(';')[0]}\r\n"
    assert open_page(world, "web-one", "/", session)[0].startswith("HTTP/1.1 200")
    world.server.public.add("node-app")
    # The refusal above is remembered for a short time.
    eventually(lambda: open_page(world, "node-app")[0].startswith("HTTP/1.1 200"), 40)
    with socket.create_connection(("127.0.0.1", world.port), 30) as browser:
        browser.sendall(f"GET /socket HTTP/1.1\r\nHost: web-one.localhost:{world.port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                        f"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n{session}\r\n".encode())  # gitleaks:allow (the sample of RFC 6455)
        browser.settimeout(10)
        head = browser.recv(1000)
        assert b" 101 " in head and b"s3pPLMBiTxaQ9kYGzzhZRbK+xOo=" in head
        for text in (b"one", b"two"):
            browser.sendall(text)
            assert browser.recv(100) == b"echo " + text


def test_apps_go_on_without_the_server_and_without_the_helper(world, web, other):
    before = world.container(web), world.container(other)
    world.server.away = True
    time.sleep(3)
    world.server.public.add("web-one")
    assert (world.container(web), world.container(other)) == before
    world.stop(signal.SIGKILL)
    time.sleep(2)
    assert (world.container(web), world.container(other)) == before
    mark = len(world.server.reports)
    world.start()
    time.sleep(5)
    assert (world.container(web), world.container(other)) == before
    world.server.away = False
    world.ready()
    assert world.ask(web, "/")["user"] == 10001 and (world.container(web), world.container(other)) == before
    world.server.until(lambda: any(item.app_id == web["app_id"] and item.state == "running" for item in world.server.reports[mark:]), 20)
    # The secret is known again for the logs, although it is written down nowhere in the files of the helper.
    _answer, body = world.server.call(web, action="logs")
    assert SECRET not in body.decode()


def test_apps_come_back_after_a_restart_of_the_computer(world, web, other):
    """Like after a power cut: every container has ended, and the server is not there yet."""
    world.stop()
    ours = podman("ps", "--quiet", f"--filter=name={PREFIX}-").split()
    podman("stop", "--time=0", *ours)
    world.server.away = True
    began = time.monotonic()
    world.start()
    end = time.monotonic() + 60
    while time.monotonic() < end and not all(world.container(app).endswith("running") for app in (web, other)):
        time.sleep(0.5)
    print(f"\nBoth apps run again without the server after {time.monotonic() - began:.1f} s")
    world.server.away = False
    world.ready()
    assert world.ask(web, "/")["user"] == 10001 and world.ask(other, "/")["hello"] == "from node"
    assert world.ask(web, "/get?url=https://pypi.org/simple/six/")["status"] == 200


def test_data_stay_and_have_a_limit(world):
    app = world.server.app("keeper", {"main.py": WEB}, web_plan(data_path="/data"))
    assert world.server.build(app).state == "built" and world.server.start(app).state == "running"
    assert [world.ask(app, "/data") for _ in range(2)] == [1, 2]
    world.server.version(app, {"main.py": WEB.replace('"one"', '"two"')}, web_plan(data_path="/data"))
    assert world.server.build(app).state == "built" and world.server.start(app).state == "running"
    assert world.ask(app, "/data") == 3 and world.ask(app, "/")["hello"] == "two"
    # A bad version with data: the old one is started again.
    world.server.version(app, {"main.py": "raise SystemExit(1)"}, web_plan(data_path="/data"))
    assert world.server.build(app).state == "built" and world.server.start(app).state == "failed"
    assert world.ask(app, "/data") == 4
    mark = len(world.server.reports)
    assert world.ask(app, "/fill?mb=60") == "written"
    world.ask(app, "/data")
    podman("unshare", "sh", "-c", f"dd if=/dev/zero of=$(podman volume inspect --format='{{{{.Mountpoint}}}}' {PREFIX}-data-{app['app_id'][4:]})/more bs=1M count=20")
    report = world.server.until(lambda: next((item for item in world.server.reports[mark:] if item.error_code == "data_full"), None), 40, "data_full")
    assert report.state == "failed" and "64 MB" in report.error and world.container(app) == ""
    assert world.server.result(world.server.order(app, "remove", remove_data=False), {"removed", "failed"}, 40).state == "removed"
    assert app["app_id"][4:] in podman("volume", "ls", "--quiet")


def test_what_the_server_does_not_want_is_stopped(world, other):
    with world.server.lock:
        world.server.wanted.pop(other["app_id"])
    world.server.until(lambda: world.server.reports[-1].app_id == other["app_id"] and world.server.reports[-1].state == "stopped"
                       or any(item.app_id == other["app_id"] and item.state == "stopped" for item in world.server.reports[-10:]), 40, "stopped")
    assert world.container(other) == ""


def test_a_container_file_of_the_project(world):
    file = f"FROM {PYTHON.removeprefix('docker.io/library/')} AS base\nRUN python try.py || true\nCOPY . /srv\nWORKDIR /srv\nRUN python try_network.py && cp /work/out/network.txt seen.txt\nRUN mkdir -p .out && cp seen.txt .out/network.txt\nCMD [\"python\", \"main.py\"]\n"
    plan = web_plan(mode="containerfile", containerfile="Containerfile", argv=[], build_image="", run_image="", build_hosts=["pypi.org"])
    app = world.server.app("own-file", {"Containerfile": file.replace("try_network.py &&", "try_network.py &&"), "main.py": WEB,
                                        "try_network.py": TRY_NETWORK.replace("mkdir(exist_ok=True)", "mkdir(parents=True, exist_ok=True)")}, plan)
    built = world.server.build(app)
    assert built.state == "built", (built.error, built.log_tail[-1500:])
    assert world.server.start(app).state == "running"
    found = world.ask(app, "/")
    assert found["user"] == 10001 and found["cwd"] == "/srv"
    assert world.ask(app, "/built")["network_in_build"] == "closed"
    for line, code in (("RUN --network=host id", "containerfile_not_allowed"), ("RUN\t--mount=type=cache,id=../../x,target=/x id", "containerfile_not_allowed"),
                       ("RUN python -c \"import urllib.request as u; u.urlopen('https://example.org')\"", "host_not_allowed"),
                       ("RUN python -c \"x=bytearray(900*1048576)\"", "build_failed")):
        world.server.version(app, {"Containerfile": f"FROM {PYTHON}\n{line}\n", "main.py": WEB}, plan)
        built = world.server.build(app)
        assert built.state == "failed" and built.error_code == code, built
    assert world.server.result(world.server.order(app, "remove", remove_data=True), {"removed", "failed"}, 40).state == "removed"


def test_a_container_file_with_parts_and_a_cache(world):
    """What people write today: several parts, a cache, comments between the lines, Windows line ends. The build tool gets one plain line for each."""
    file = ("# syntax=docker/dockerfile:1\nARG KIND=slim\nFROM --platform=$BUILDPLATFORM " + PYTHON.removeprefix("docker.io/library/").replace("slim", "${KIND}") + " AS Build\nWORKDIR /build\n"
            "ADD requirements.txt ./\nRUN --mount=type=cache,target=/root/.cache/pip,sharing=locked \\\n\t# only this one\n\tpip install --target packages \\\n\n\t\t-r requirements.txt && printf 'a\\tb %s' $((1 << 4)) > shift.txt\n"
            "COPY . .\nfrom build as checked\nRUN python -c 'import sys; sys.path.insert(0, \"packages\"); import six; print(\"six is\", six.__version__)'\n"
            "FROM " + PYTHON + "\nCOPY --link --from=build --chown=10001:10001 /build /srv\nCOPY --from=0 /build/shift.txt /srv/shift.txt\nENV PYTHONPATH=/srv/packages \\\n    GREETING=\"Größe\"\nWORKDIR /srv\nCMD [\"python\", \"main.py\"]\n")
    main = WEB.replace('VERSION = "one"', 'import os, six\nVERSION = " ".join([open("/srv/shift.txt").read(), os.environ["GREETING"], six.__name__])')
    app = world.server.app("parts", {"Containerfile": file.replace("\n", "\r\n"), "main.py": main, "requirements.txt": "six\n"}, web_plan(
        mode="containerfile", containerfile="Containerfile", argv=[], build_image="", run_image="", build_hosts=["pypi.org", "files.pythonhosted.org"]))
    built = world.server.build(app)
    assert built.state == "built", (built.error, built.log_tail[-1500:])
    assert "--mount" not in built.log_tail
    assert world.server.start(app).state == "running"
    assert world.ask(app, "/")["hello"] == "a\tb 16 Größe six"
    assert world.server.result(world.server.order(app, "remove", remove_data=True), {"removed", "failed"}, 40).state == "removed"


def test_a_stop_comes_through_while_a_start_hangs(world):
    """A program that sends one "100 Continue" after the other never becomes healthy, and must not hold its lane."""
    text = ("import os, socket, threading, time\nserver = socket.create_server(('0.0.0.0', int(os.environ['PORT'])))\n"
            "def talk(one):\n    try:\n        while True:\n            one.sendall(b'HTTP/1.1 100 Continue\\r\\n\\r\\n'); time.sleep(0.05)\n    except OSError:\n        pass\n"
            "while True:\n    threading.Thread(target=talk, args=(server.accept()[0],), daemon=True).start()\n")
    app = world.server.app("endless", {"main.py": text}, web_plan(health={"path": "/", "every_seconds": 5, "start_seconds": 600}))
    assert world.server.build(app).state == "built"
    start = world.server.order(app, "start")
    eventually(lambda: world.container(app).endswith("running"), 40)
    time.sleep(3)
    began = time.monotonic()
    assert world.server.result(world.server.order(app, "stop"), {"stopped", "failed"}, 40).state == "stopped"
    print(f"\nStopped while it started: {time.monotonic() - began:.1f} s")
    assert time.monotonic() - began < 25 and world.server.result(start, {"failed", "running"}, 20).state == "failed"
    assert world.server.result(world.server.order(app, "remove", remove_data=True), {"removed", "failed"}, 40).state == "removed"


def test_system_packages_come_from_their_mirrors_only(world):
    app = world.server.app("packages", {"main.py": WEB}, web_plan(system_packages=["tree"], argv=["python", "-c", "import subprocess; print(subprocess.check_output(['tree', '--version']).decode(), flush=True); exec(open('main.py').read())"]))
    began = time.monotonic()
    built = world.server.build(app)
    assert built.state == "built", (built.error, built.log_tail[-1500:])
    print(f"\nBuilt with a system package: {time.monotonic() - began:.1f} s")
    assert world.server.start(app).state == "running"
    assert b"tree v" in world.server.call(app, action="logs")[1]
    assert world.server.result(world.server.order(app, "remove", remove_data=True), {"removed", "failed"}, 40).state == "removed"


def test_a_package_is_compiled_against_a_system_package(world):
    """psycopg2 exists only as source. Its download, its build and the finished app all need PostgreSQL files."""
    main = ("import http.server, os, psycopg2\nclass App(http.server.BaseHTTPRequestHandler):\n    def do_GET(self):\n        self.send_response(200); self.end_headers()\n"
            "        self.wfile.write(str(psycopg2.__libpq_version__).encode())\nhttp.server.HTTPServer(('0.0.0.0', int(os.environ['PORT'])), App).serve_forever()\n")
    pip = ["python", "-m", "pip"]
    plan = web_plan(system_packages=["build-essential", "libpq-dev"], build_hosts=["pypi.org", "files.pythonhosted.org"], environment={"PYTHONPATH": "/app/packages"},
                    limits={**web_plan().limits.model_dump(), "build_memory_mb": 1000, "build_disk_mb": 2048, "build_minutes": 15},
                    fetch=[step(*pip, "download", "--dest", "deps", "--no-binary", "psycopg2", "psycopg2", "setuptools", "wheel")],
                    build=[step(*pip, "install", "--no-index", "--find-links", "deps", "--no-binary", "psycopg2", "--target", "packages", "psycopg2")])
    app = world.server.app("postgres-app", {"main.py": main}, plan)
    began = time.monotonic()
    built = world.server.build(app, 900)
    assert built.state == "built", (built.error, built.log_tail[-1500:])
    print(f"\npsycopg2 compiled from source: {time.monotonic() - began:.1f} s, image {int(podman('image', 'inspect', '--format={{.Size}}', built.image_id.split(':')[1])) // 1_000_000} MB")
    assert world.server.start(app).state == "running"
    answer, body = world.server.call(app, "/")
    assert answer.status == 200 and int(body) >= 100_000
    assert world.server.result(world.server.order(app, "remove", remove_data=True), {"removed", "failed"}, 40).state == "removed"


def test_a_build_can_be_taken_back(world):
    app = world.server.app("slow-build", {"main.py": WEB}, web_plan(build=[step("python", "-c", "import time; time.sleep(200)")]))
    order = world.server.order(app, "build")
    world.server.until(lambda: any(item.order_id == order and item.step.startswith("build") for item in world.server.reports), 60)
    world.server.cancel(order)
    report = world.server.result(order, {"failed"}, 40)
    assert report.error_code == "cancelled"
    assert podman("ps", "--all", "--quiet", f"--filter=label=lynewright.app-id={app['app_id']}") == ""


def test_a_build_that_fills_the_disk_is_stopped(world):
    app = world.server.app("full-build", {"main.py": WEB}, web_plan(limits={**web_plan().limits.model_dump(), "build_disk_mb": 256}, build=[
        step("python", "-c", "import time\nfor n in range(6): open(f'/work/big{n}','wb').write(b'x'*100*1048576); print(n, flush=True)\ntime.sleep(100)")]))
    report = world.server.build(app)
    assert report.state == "failed" and report.error_code == "build_disk_over", report


def test_nothing_is_left_after_removing(world, web):
    assert world.server.result(world.server.order(web, "remove", remove_data=True), {"removed", "failed"}, 60).state == "removed"
    label = f"--filter=label=lynewright.app-id={web['app_id']}"
    assert podman("ps", "--all", "--quiet", label) == "" and podman("images", "--quiet", label) == ""
    assert web["app_id"][4:16] not in podman("network", "ls", "--quiet") + podman("secret", "ls") + podman("volume", "ls", "--quiet")
