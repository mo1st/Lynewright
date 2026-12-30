"""The second process that reads what strangers wrote: its limits, its answers and what it does not get."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import time

import pytest

from app.services import app_reading, app_reading_child
from app.services.app_setup import inspect_source, look_at_source
from app.services.app_wrappers import commands_from_help, python_functions
from app.services.platform_services import PlatformOperationError, PlatformValidationError

WEB = {"requirements.txt": "flask\n", "app.py": "from flask import Flask\napp = Flask(__name__)\n"}
# Asks the child for things that no reader does. It is put in place of the real start.
_STRANGE = app_reading._START.replace(
    "import serve; serve()",
    "import serve, _JOBS\nimport os, time\n"
    "_JOBS.update(sleep=lambda v: time.sleep(v['seconds']), eat=lambda v: len(bytearray(v['size'])), end=lambda v: os._exit(3), "
    "look=lambda v: [sorted(os.environ), sorted(name for name in sys.modules if name.startswith('app.')), print('noise')], wrong=lambda v: 1 / 0)\nserve()")


@pytest.fixture(autouse=True)
def fresh():
    app_reading.close()
    yield
    app_reading.close()


@pytest.fixture
def strange(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_reading, "_START", _STRANGE)


def test_the_answer_is_the_same_as_without_it_and_the_process_is_used_again() -> None:
    assert inspect_source(WEB).to_dict() == look_at_source(WEB).to_dict()
    first = app_reading._idle[0]
    began = time.perf_counter()
    assert inspect_source(WEB, port=9000).plan.port == 9000
    assert time.perf_counter() - began < 1.5 and app_reading._idle == [first]
    assert [item.id for item in commands_from_help("tool", "Usage: tool [options] FILE\n\nOptions:\n  -n, --count N  How many\n")] == ["tool"]
    assert [item.name for item in python_functions({"a.py": b"def add(a: int, b: int) -> int:\n    return a + b\n"})] == ["add"]


def test_a_text_that_takes_too_long_is_stopped_and_the_next_one_works(strange: None, monkeypatch: pytest.MonkeyPatch) -> None:
    app_reading.read("look")
    monkeypatch.setattr(app_reading, "SECONDS", 1)
    began = time.perf_counter()
    with pytest.raises(PlatformValidationError, match="within the limits"):
        app_reading.read("sleep", seconds=60)
    assert time.perf_counter() - began < 4 and not app_reading._idle
    monkeypatch.setattr(app_reading, "SECONDS", 15)
    assert inspect_source(WEB).plan is not None


def test_a_process_that_ends_or_fails_is_an_ordinary_error(strange: None) -> None:
    with pytest.raises(PlatformValidationError, match="within the limits"):
        app_reading.read("end")
    with pytest.raises(PlatformValidationError, match="could not be read"):
        app_reading.read("wrong")
    assert inspect_source(WEB).plan is not None


def test_it_gets_no_secrets_and_no_database(strange: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_API_TOKEN", "secret")
    monkeypatch.setenv("SOME_API_KEY", "secret")
    monkeypatch.setenv("LYNEWRIGHT_APP_REGISTRIES", "docker.io,ghcr.io")
    names, modules, _ = app_reading.read("look")
    assert "LYNEWRIGHT_APP_REGISTRIES" in names and not {"LYNEWRIGHT_API_TOKEN", "SOME_API_KEY"} & set(names)
    inspect_source(WEB)
    assert "app.database" not in app_reading.read("look")[1] and "app.database" not in modules
    monkeypatch.delenv("LYNEWRIGHT_APP_REGISTRIES")
    assert "LYNEWRIGHT_APP_REGISTRIES" not in app_reading.read("look")[0]


@pytest.mark.skipif(sys.platform != "linux", reason="Only Linux limits the memory of a process.")
def test_its_memory_is_limited(strange: None) -> None:
    with pytest.raises(PlatformValidationError, match="too large"):
        app_reading.read("eat", size=3_000_000_000)
    assert app_reading.read("eat", size=1000) == 1000


def test_only_a_few_run_at_once_and_waiting_has_an_end(strange: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_reading, "WAIT_SECONDS", 0.2)
    with ThreadPoolExecutor(app_reading.PROCESSES) as pool:
        busy = [pool.submit(app_reading.read, "sleep", seconds=3) for _ in range(app_reading.PROCESSES)]
        time.sleep(0.5)
        with pytest.raises(PlatformOperationError, match="Try again"):
            app_reading.read("look")
        assert [item.result() for item in busy] == [None] * app_reading.PROCESSES
    assert len(app_reading._idle) == app_reading.PROCESSES


def test_only_one_slow_text_is_read_at_a_time_and_the_others_go_on(strange: None, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_reading, "QUICK_SECONDS", 1)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(app_reading.read, "sleep", seconds=5)
        time.sleep(1.5)                                                     # it has the place for slow texts now
        second = pool.submit(app_reading.read, "sleep", seconds=60)
        time.sleep(0.2)
        began = time.perf_counter()
        assert app_reading.read("eat", size=10) == 10                       # waits until the second one is stopped
        assert time.perf_counter() - began < 5
        with pytest.raises(PlatformOperationError, match="another large project"):
            second.result()
        assert first.result() is None
    assert app_reading.read("sleep", seconds=2) is None                     # the place is free again


def test_only_a_few_may_wait(strange: None, monkeypatch: pytest.MonkeyPatch) -> None:
    app_reading.read("look")
    held = [app_reading._free.acquire() for _ in range(app_reading.PROCESSES)] + [app_reading._waiting.acquire() for _ in range(app_reading.MAX_WAITING)]
    try:
        began = time.perf_counter()
        with pytest.raises(PlatformOperationError, match="reading other projects"):
            app_reading.read("look")
        assert time.perf_counter() - began < 1
    finally:
        for number in range(len(held)):
            (app_reading._free if number < app_reading.PROCESSES else app_reading._waiting).release()


def test_an_archive_keeps_its_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services import app_setup

    archive = tmp_path / "a.tar.gz"
    archive.write_bytes(app_setup.archive_from_files(WEB))
    assert app_setup.inspect_archive(archive).plan == look_at_source(WEB).plan
    monkeypatch.setattr(app_setup, "_limits", lambda: (1_000_000, 1_000_000, 1, 1_000_000))
    with pytest.raises(PlatformValidationError, match="at most 1 files"):
        app_setup.inspect_archive(archive)


def test_every_error_of_the_readers_is_known_to_it() -> None:
    """The child has a small stand-in for this module, so a reader may not use more of it than is there."""
    import ast

    folder = Path(app_reading_child.__file__).parent
    names = set()
    for path in [*folder.glob("app_setup*.py"), *folder.glob("app_wrappers*.py"), folder / "app_command_words.py", folder / "apps_openapi.py", folder / "yaml_bounds.py"]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module == "app.services.platform_services":
                names |= {item.name for item in node.names}
    assert names <= {"PlatformServiceError", "PlatformValidationError", "PlatformOperationError"}
