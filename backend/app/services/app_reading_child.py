"""The second process of ``app_reading``. It reads one text after the other until its input ends."""
from __future__ import annotations

import json
import os
import pickle
import signal
import sys
import time
import types
from typing import Any, BinaryIO


def _light_errors() -> None:
    """The readers need only these names. The real module also loads the database and the network, which nobody needs here."""
    module = types.ModuleType("app.services.platform_services")
    module.PlatformServiceError = type("PlatformServiceError", (Exception,), {})
    for name in ("PlatformValidationError", "PlatformOperationError"):
        setattr(module, name, type(name, (module.PlatformServiceError,), {}))
    sys.modules[module.__name__] = module


def _limit(seconds: int, memory: int) -> None:
    """Limits of Linux and macOS. On Windows only the time limit of the server counts."""
    try:
        import resource
    except ImportError:
        return
    for kind, most in (("RLIMIT_CORE", 0), ("RLIMIT_AS", memory), ("RLIMIT_CPU", int(time.process_time()) + seconds + 5)):
        try:
            _, hard = resource.getrlimit(getattr(resource, kind))
            resource.setrlimit(getattr(resource, kind), (most if hard == resource.RLIM_INFINITY else min(most, hard), hard))
        except (OSError, ValueError):
            pass            # this system does not know this limit


def _archive(values: dict[str, Any]) -> Any:
    from app.services import app_setup

    app_setup._limits = lambda: tuple(values["limits"])
    return app_setup.look_at_archive(values["path"], **values["answers"]).to_dict()


def _source(values: dict[str, Any]) -> Any:
    from app.services import app_setup

    return app_setup.look_at_source(values["files"], **values["answers"]).to_dict()


def _description(values: dict[str, Any]) -> Any:
    from app.services import apps_openapi

    return apps_openapi.parse_here(values["body"])


def _prepared(values: dict[str, Any]) -> Any:
    from app.services import apps_openapi

    return apps_openapi.prepare_here(values["document"], title=values["title"])


def _help(values: dict[str, Any]) -> Any:
    from app.services.app_wrappers_commands import parse_commands

    return [item.model_dump(mode="json") for item in parse_commands(values["program"], values["text"])]


def _functions(values: dict[str, Any]) -> Any:
    from dataclasses import asdict

    from app.services.app_wrappers_python import find_functions

    return [asdict(item) for item in find_functions(values["files"])]


_JOBS = {"archive": _archive, "source": _source, "description": _description, "prepared": _prepared, "help": _help, "functions": _functions}


def _answer(job: dict[str, Any]) -> bytes:
    from app.services.platform_services import PlatformServiceError

    for name in list(os.environ):
        if name.startswith("LYNEWRIGHT_"):
            del os.environ[name]
    os.environ.update(job["settings"])
    try:
        _limit(job["seconds"], job["memory"])
        return json.dumps({"value": _JOBS[job["what"]](job["values"])}, default=str).encode()
    except PlatformServiceError as exc:
        return json.dumps({"refused": str(exc)}).encode()
    except MemoryError:
        return json.dumps({"refused": "This is too large to be read."}).encode()
    except Exception as exc:  # the server only learns the kind: a text of a stranger does not belong into its log
        return json.dumps({"problem": type(exc).__name__}).encode()


def _exactly(stream: BinaryIO, size: int) -> bytes:
    body = stream.read(size)
    if len(body) != size:
        raise SystemExit
    return body


def serve() -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)       # the server ends it by closing its input
    # Nothing that a library prints may end up between the answers.
    given, answers = sys.stdin.buffer, os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    _light_errors()
    answers.write(b"+")        # ready; the time for the first text begins now
    answers.flush()
    while True:
        job = pickle.loads(_exactly(given, int.from_bytes(_exactly(given, 8), "big")))
        body = _answer(job)
        answers.write(len(body).to_bytes(8, "big") + body)
        answers.flush()
        del job, body
