import json
import os
import time

import pytest
from cryptography.hazmat.primitives.serialization import (
    BestAvailableEncryption, Encoding, PrivateFormat, PublicFormat,
)

from deployer import local_signing_session as session
from deployer.management_journal import canonical, expected_decision
from deployer.management_service import RestartManager
from deployer.test_management_restart import configuration, setup_restart, TOKEN


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX named pipe")
def test_request_pipe_is_rejected_without_waiting_for_writer(tmp_path):
    request = tmp_path / "pipe"
    os.mkfifo(request)
    with pytest.raises(ValueError, match="regular file"):
        session.read_request(request)


@pytest.fixture
def local_session(setup_restart, tmp_path, monkeypatch):
    identity, host, key, _, _ = setup_restart
    config, client = identity.authenticate(TOKEN)
    record = RestartManager(identity, host).prepare(config, client, "api")
    request = tmp_path / "request.json"
    request.write_text(json.dumps(record))
    private = tmp_path / "key.pem"
    private.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8,
                                         BestAvailableEncryption(b"disposable-test")))
    output = tmp_path / "decisions"
    output.mkdir()
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw).hex()
    argv = ["local_signing_session", "--role", "management", "--installation",
            record["intent"]["installation_id"], "--audience", record["intent"]["audience"],
            "--public-key", public, "--private-key", str(private), "--output-directory", str(output)]
    monkeypatch.setattr(session.sys, "argv", argv)
    monkeypatch.setattr(session.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(session.sys.stdout, "isatty", lambda: True)
    unlocks = []
    monkeypatch.setattr(session.getpass, "getpass", lambda _: (unlocks.append(True), "disposable-test")[1])
    return record, request, output, key, unlocks


def answers(monkeypatch, values):
    replies = iter(values)
    def read(prompt, deadline):
        reply = next(replies)
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            return reply()
        return reply
    monkeypatch.setattr(session, "terminal_input", read)


def test_one_unlock_multiple_exact_decisions(local_session, monkeypatch):
    record, request, output, key, unlocks = local_session
    second = json.loads(json.dumps(record))
    second["intent"]["id"] = "b" * 32
    import hashlib
    second["digest"] = hashlib.sha256(canonical(second["intent"])).hexdigest()
    other = request.with_name("other.json")
    other.write_text(json.dumps(second))
    answers(monkeypatch, [str(request), "approve", str(other), "refuse", "quit"])
    session.main()
    assert unlocks == [True]
    for value, choice in ((record, "approve"), (second, "refuse")):
        decision = json.loads((output / (value["intent"]["id"] + ".decision.json")).read_text())
        assert set(decision) == {"operation_id", "choice", "signature_hex"}
        assert decision["choice"] == choice
        key.public_key().verify(bytes.fromhex(decision["signature_hex"]),
                                canonical(expected_decision(value["intent"], value["digest"], choice)))


@pytest.mark.parametrize("reply", ["", "yes", EOFError(), KeyboardInterrupt(), TimeoutError()])
def test_missing_confirmation_publishes_nothing(local_session, monkeypatch, reply):
    _, request, output, _, _ = local_session
    answers(monkeypatch, [str(request), reply, "quit"])
    session.main()
    assert not list(output.iterdir())


def test_changed_bytes_after_review_fail(local_session, monkeypatch):
    _, request, output, _, _ = local_session
    def change():
        request.write_bytes(request.read_bytes() + b" ")
        return "approve"
    answers(monkeypatch, [str(request), change, "quit"])
    session.main()
    assert not list(output.iterdir())


def test_duplicate_output_is_not_overwritten(local_session, monkeypatch):
    record, request, output, _, _ = local_session
    destination = output / (record["intent"]["id"] + ".decision.json")
    destination.write_text("existing")
    answers(monkeypatch, [str(request), "quit"])
    session.main()
    assert destination.read_text() == "existing"


def test_signed_cancel(local_session, monkeypatch):
    record, request, output, _, _ = local_session
    answers(monkeypatch, [str(request), "cancel", "quit"])
    session.main()
    assert json.loads((output / (record["intent"]["id"] + ".decision.json")).read_text())["choice"] == "cancel"


@pytest.mark.parametrize("field,value", [("installation_id", "foreign"), ("audience", "https://foreign/mcp"),
                                         ("expires_at", 1)])
def test_foreign_or_expired_request_fails(local_session, monkeypatch, field, value):
    record, request, output, _, _ = local_session
    import hashlib
    record["intent"][field] = value
    record["digest"] = hashlib.sha256(canonical(record["intent"])).hexdigest()
    request.write_text(json.dumps(record))
    answers(monkeypatch, [str(request), "quit"])
    session.main()
    assert not list(output.iterdir())


def test_wrong_key_rejected_before_review(local_session, monkeypatch):
    _, _, output, _, _ = local_session
    args = list(session.sys.argv)
    args[args.index("--public-key") + 1] = "0" * 64
    monkeypatch.setattr(session.sys, "argv", args)
    with pytest.raises(SystemExit, match="does not match"):
        session.main()
    assert not list(output.iterdir())


@pytest.mark.parametrize("absolute", [False, True])
def test_session_deadlines_close_before_signing(local_session, monkeypatch, absolute):
    _, request, output, _, _ = local_session
    clock = [100.0]
    monkeypatch.setattr(session.time, "monotonic", lambda: clock[0])
    if absolute:
        monkeypatch.setattr(session, "ABSOLUTE_SECONDS", 10)
    deadlines = []
    def read(prompt, deadline):
        deadlines.append(deadline)
        clock[0] = deadline
        return str(request)
    monkeypatch.setattr(session, "terminal_input", read)
    session.main()
    assert deadlines == [110.0 if absolute else 700.0]
    assert not list(output.iterdir())


def test_expiry_during_confirmation_fails(local_session, monkeypatch):
    record, request, output, _, _ = local_session
    def expire():
        monkeypatch.setattr(time, "time", lambda: record["intent"]["expires_at"] + 1)
        return "approve"
    answers(monkeypatch, [str(request), expire, "quit"])
    session.main()
    assert not list(output.iterdir())


def test_unencrypted_key_is_rejected(local_session):
    _, _, output, key, unlocks = local_session
    from cryptography.hazmat.primitives.serialization import NoEncryption
    private = session.sys.argv[session.sys.argv.index("--private-key") + 1]
    from pathlib import Path
    Path(private).write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    with pytest.raises(SystemExit, match="encrypted"):
        session.main()
    assert unlocks == []
    assert not list(output.iterdir())


def test_piped_input_cannot_unlock(local_session, monkeypatch):
    _, _, output, _, unlocks = local_session
    monkeypatch.setattr(session.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit, match="human-operated"):
        session.main()
    assert unlocks == []
    assert not list(output.iterdir())


def test_terminal_deadline_without_input(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(session, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(session.select, "select", lambda *args: ([], [], []))
    with pytest.raises(TimeoutError):
        session.terminal_input("", time.monotonic() + 600)


def test_oversized_request_is_rejected(local_session, monkeypatch):
    _, request, output, _, _ = local_session
    request.write_bytes(b" " * 131073)
    answers(monkeypatch, [str(request), "quit"])
    session.main()
    assert not list(output.iterdir())


def test_read_request_never_reads_above_limit(tmp_path, monkeypatch):
    from io import BytesIO
    import os
    path = tmp_path / "large.json"
    path.write_bytes(b" " * 200000)
    class BoundedFile(BytesIO):
        def fileno(self):
            return descriptor
        def read(self, size=-1):
            assert size == 131073
            return super().read(size)
    with path.open("rb") as regular:
        descriptor = regular.fileno()
        monkeypatch.setattr(session.os, "open", lambda *args: descriptor)
        monkeypatch.setattr(session.os, "fdopen", lambda *args: BoundedFile(b" " * 200000))
        with pytest.raises(ValueError, match="too large"):
            session.read_request(path)
