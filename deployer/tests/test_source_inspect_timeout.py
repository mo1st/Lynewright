"""Private runtimes: a Podman timeout or error while checking is "could not check" as well."""
import pytest

from deployer.source_companions import CompanionHosting
from deployer.source_control import SourceCommandError, SourceCommandTimeout
from test_source_runtime_recovery import runtime, worker_for


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.delenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_SECONDS", raising=False)
    monkeypatch.delenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES", raising=False)


def stuck(worker, words, error=lambda: SourceCommandTimeout("Source worker command exceeded its control bounds.")):
    real = worker.podman

    def podman(args, **kwargs):
        if tuple(args[:len(words)]) == words:
            raise error()
        return real(args, **kwargs)

    worker.podman = podman


def row(worker):
    return worker.db.execute("SELECT * FROM runtimes").fetchone()


def errors(observations):
    return [payload.get("error_code") for path, payload in observations if path.endswith("/observe") and payload.get("error_code")]


@pytest.mark.parametrize("words, error", [
    (("container", "exists"), lambda: SourceCommandTimeout("limit")),
    (("container", "exists"), lambda: SourceCommandError("podman error", 125)),
    (("inspect", "--format=json"), lambda: SourceCommandTimeout("limit")),
])
def test_runtime_check_failure_leaves_everything_unchanged(words, error):
    worker, intent, envelope, _container, commands, observations = worker_for(runtime(), state="running")
    stuck(worker, words, error)
    worker.recover_existing(row(worker), envelope)
    assert errors(observations) == []
    assert row(worker)["phase"] == "running"
    assert not any(command[0] in {"start", "rm"} for command in commands)


def test_repeated_runtime_check_failures_report_recoverable_attention_once(monkeypatch):
    monkeypatch.setenv("LYNEWRIGHT_DEPLOYER_CHECK_ATTENTION_FAILURES", "3")
    worker, intent, envelope, _container, _commands, observations = worker_for(runtime(), state="running")
    healthy = worker.podman
    stuck(worker, ("inspect", "--format=json"))
    for _ in range(5):
        worker.recover_existing(row(worker), envelope)
    assert errors(observations) == ["runtime_requires_attention"]
    assert row(worker)["phase"] == "running"
    worker.podman = healthy  # load passed: the next good check reports running again
    worker.recover_existing(row(worker), envelope)
    assert observations[-1][1]["state"] == "running" and worker._unchecked() == {}


def test_terminal_removal_timeout_is_retried_not_identity_mismatch():
    worker, intent, envelope, container, commands, observations = worker_for(
        runtime(), state="running", lease={"active": False, "terminal": True, "reason": "worker_revoked"})
    stuck(worker, ("rm",))
    worker.recover_existing(row(worker), envelope)
    assert errors(observations) == []
    assert row(worker)["phase"] == "running"


def test_companion_check_timeout_is_not_identity_mismatch():
    intent = runtime(brokered=True)
    hosting = CompanionHosting.__new__(CompanionHosting)

    def inspect(*_args):
        raise SourceCommandTimeout("limit")

    hosting.inspect = inspect
    hosting.worker = None
    with pytest.raises(SourceCommandTimeout):
        hosting.recover(intent, "digest")
    worker, intent, envelope, _container, commands, observations = worker_for(
        intent, state="running", broker=type("B", (), {"healthy": lambda *_: (_ for _ in ()).throw(SourceCommandTimeout("limit"))})())
    worker.recover_existing(row(worker), envelope)
    assert errors(observations) == []
    assert row(worker)["phase"] == "running"


def test_companion_real_mismatch_keeps_todays_report():
    intent = runtime(brokered=True)
    worker, intent, envelope, _container, _commands, observations = worker_for(
        intent, state="running", broker=type("B", (), {"healthy": lambda *_: (_ for _ in ()).throw(RuntimeError("Companion ownership or image changed."))})())
    worker.recover_existing(row(worker), envelope)
    assert errors(observations) == ["broker_companion_identity_mismatch"]
