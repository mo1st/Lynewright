from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.core_tools import CoreToolRuntime
from app.services.vps_access.error_texts import explain
from app.services.vps_access.tools import register_vps_tools


READ_TOOLS = {
    "vps.projects.list", "vps.files.list", "vps.files.read", "vps.files.search", "vps.logs.tail",
    "vps.services.inspect", "vps.resources.snapshot",
}


def test_vps_stays_unregistered_without_reader_socket(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "readonly")
    monkeypatch.setenv("LYNEWRIGHT_VPS_POLICY", "configured-policy.json")
    monkeypatch.delenv("LYNEWRIGHT_VPS_READER_SOCKET", raising=False)
    runtime = CoreToolRuntime()

    register_vps_tools(runtime)

    assert not runtime.definitions()


def test_socket_registration_exposes_only_read_tools_and_forwards_actor(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "readonly")
    monkeypatch.setenv("LYNEWRIGHT_VPS_READER_SOCKET", "/run/lw-vps-reader/reader.sock")
    calls = []

    def fake_request(path, operation, actor, args):
        calls.append((path, operation, actor, args))
        return {"v": 1, "id": "fixture", "ok": True, "code": "ok", "environment": "staging",
                "data": {"text": "safe", "project_id": args.get("project")}}

    monkeypatch.setattr("app.services.vps_access.reader_client.request", fake_request)
    runtime = CoreToolRuntime()

    register_vps_tools(runtime)

    definitions = {item.name: item for item in runtime.definitions()}
    assert set(definitions) == READ_TOOLS
    assert all(item.capability == "vps:read" and item.read_only for item in definitions.values())
    assert not any(name.startswith(("vps.patch.", "vps.service.")) for name in definitions)

    actor = SimpleNamespace(client_id="client-1", tenant_id="tenant-2")
    result = definitions["vps.files.read"].handler(actor, {"project": "lynewright-staging", "path": "notes.txt"})
    assert result == {"text": "safe", "project_id": "lynewright-staging", "environment": "staging"}
    assert calls == [(
        "/run/lw-vps-reader/reader.sock", "files.read",
        {"client_id": "client-1", "tenant_id": "tenant-2"},
        {"project": "lynewright-staging", "path": "notes.txt"},
    )]


def test_optional_arguments_that_a_client_leaves_out_are_not_sent(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "readonly")
    monkeypatch.setenv("LYNEWRIGHT_VPS_READER_SOCKET", "/run/lw-vps-reader/reader.sock")
    sent = []
    monkeypatch.setattr("app.services.vps_access.reader_client.request",
                        lambda _p, operation, _a, args: sent.append((operation, args)) or {"ok": True, "data": {}})
    runtime = CoreToolRuntime()
    register_vps_tools(runtime)
    tools = {item.name: item for item in runtime.definitions()}
    actor = SimpleNamespace(client_id="client-1", tenant_id="tenant-2")

    tools["vps.files.read"].handler(actor, {"project": "site", "path": "a.txt", "offset": None, "length": None})
    tools["vps.files.list"].handler(actor, {"project": "site", "prefix": None, "offset": 0, "limit": None})

    assert sent == [("files.read", {"project": "site", "path": "a.txt"}), ("files.list", {"project": "site", "offset": 0})]


def test_vps_mode_refuses_unknown_value(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "unknown")
    runtime = CoreToolRuntime()
    with pytest.raises(RuntimeError, match="unset or 'readonly'"):
        register_vps_tools(runtime)
    assert not runtime.definitions()


def test_socket_error_dict_passes_freshness_through(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "readonly")
    monkeypatch.setenv("LYNEWRIGHT_VPS_READER_SOCKET", "/run/lw-vps-reader/reader.sock")
    freshness = {
        "snapshot_age_seconds": 1000, "stale_after_seconds": 900,
        "collector_last_started_at": None, "collector_last_finished_at": None,
        "collector_state": "unknown",
    }
    monkeypatch.setattr(
        "app.services.vps_access.reader_client.request",
        lambda *_args: {
            "v": 1, "id": "fixture", "ok": False, "code": "spool_stale",
            "environment": "production", "data": None, "freshness": freshness,
        },
    )
    runtime = CoreToolRuntime()
    register_vps_tools(runtime)
    handler = {item.name: item for item in runtime.definitions()}["vps.resources.snapshot"].handler

    result = handler(SimpleNamespace(client_id="client", tenant_id="tenant"), {})

    assert result == {
        "error": "spool_stale", "message": explain("spool_stale"), "environment": "production", "freshness": freshness,
    }


def test_every_error_code_of_the_server_services_has_a_plain_sentence() -> None:
    import re
    from pathlib import Path

    from app.services.vps_access import error_texts

    folder = Path(error_texts.__file__).parent
    source = "\n".join(path.read_text(encoding="utf-8") for path in folder.glob("*.py") if path.name != "error_texts.py")
    codes = set(re.findall(r"(?:AccessDenied|ReaderClientError|WireError|ApprovalRefused)\(\s*\"([a-z_]+)\"", source))
    assert len(codes) > 35
    assert not codes - set(error_texts._TEXTS)
    for code, text in error_texts._TEXTS.items():
        assert text.endswith(".") and code not in text and "/" not in text and len(text) < 220, code
    assert "cannot be reached" in explain("ConnectionRefusedError")


def test_old_reader_error_without_freshness_keeps_legacy_shape(monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_VPS_MODE", "readonly")
    monkeypatch.setenv("LYNEWRIGHT_VPS_READER_SOCKET", "/run/lw-vps-reader/reader.sock")
    monkeypatch.setattr(
        "app.services.vps_access.reader_client.request",
        lambda *_args: {
            "v": 1, "id": "fixture", "ok": False, "code": "spool_stale",
            "environment": "production", "data": None,
        },
    )
    runtime = CoreToolRuntime()
    register_vps_tools(runtime)
    handler = {item.name: item for item in runtime.definitions()}["vps.resources.snapshot"].handler

    result = handler(SimpleNamespace(client_id="client", tenant_id="tenant"), {})

    assert result == {"error": "spool_stale", "message": explain("spool_stale"), "environment": "production"}
