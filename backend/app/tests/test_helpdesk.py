"""Help topics: the files, help.get, the dashboard endpoint, and clean text."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import helpdesk
from app.services.platform_capabilities import CapabilityActor
from app.services.platform_services import (
    PlatformNotFoundError, PlatformOperationError, PlatformStore,
)

ROOT = Path(__file__).resolve().parents[3]
BASE_TOPICS = {
    "what-needs-me", "approvals", "run-failed", "ai-providers", "runner-storage",
    "projects", "changing-safely", "publishing-accounts",
}


def _actor(*capabilities: str) -> CapabilityActor:
    return CapabilityActor(
        client_id="client-a", name="Client", client_type="assistant", permission_mode="restricted",
        granted_capabilities=frozenset(capabilities), tenant_id="default",
    )


def test_every_topic_file_is_complete_short_and_linked_correctly() -> None:
    topics = helpdesk.load_topics()
    ids = {topic["id"] for topic in topics}
    assert BASE_TOPICS <= ids
    assert len(topics) == len(list((ROOT / "docs" / "help").glob("*.md")))
    for topic in topics:
        assert topic["summary"] and topic["keywords"], topic["id"]
        assert 150 <= len(topic["body"].split()) <= 350, topic["id"]
        assert set(re.findall(r"\]\(help:([a-z0-9-]+)\)", topic["body"])) <= ids, topic["id"]


@pytest.mark.parametrize(("question", "expected"), [
    ("I tapped approve in Telegram and nothing happened", "approvals"),
    ("why did my run fail", "run-failed"),
    ("container runner not connected", "runner-storage"),
    ("all AI providers failed", "ai-providers"),
    ("the list of lines is empty", "projects"),
])
def test_a_question_finds_its_topic(question: str, expected: str) -> None:
    assert helpdesk.get_help(query=question)["topic"]["id"] == expected


def test_listing_unknown_topic_and_no_match() -> None:
    listed = helpdesk.get_help()
    assert [item["order"] for item in listed["topics"]] == sorted(item["order"] for item in listed["topics"])
    assert "body" not in listed["topics"][0]
    with pytest.raises(PlatformNotFoundError):
        helpdesk.get_help(topic="nothing-here")
    assert helpdesk.get_help(query="zzzz")["topics"]


def test_a_new_file_adds_a_topic_and_broken_files_are_skipped(tmp_path, monkeypatch) -> None:
    (tmp_path / "extra.md").write_text("---\nid: extra\ntitle: Extra\n---\nBody text.\n", encoding="utf-8")
    (tmp_path / "broken.md").write_text("no front matter", encoding="utf-8")
    monkeypatch.setenv("LYNEWRIGHT_HELPDIR", str(tmp_path))
    assert [item["id"] for item in helpdesk.get_help()["topics"]] == ["extra"]


def test_a_missing_folder_gives_a_message(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("LYNEWRIGHT_HELPDIR", str(tmp_path / "absent"))
    assert helpdesk.get_help(topic="approvals") == {"topics": [], "message": helpdesk.MISSING_MESSAGE}
    from app.routers import helpdesk as routes

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_user] = lambda: {"id": 1}
    client = TestClient(app)
    assert client.get("/api/help").json()["message"] == helpdesk.MISSING_MESSAGE
    assert client.get("/api/help/approvals").status_code == 404


def test_dashboard_endpoint_serves_the_same_files() -> None:
    from app.routers import helpdesk as routes

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.require_user] = lambda: {"id": 1}
    client = TestClient(app)
    assert BASE_TOPICS <= {item["id"] for item in client.get("/api/help").json()["topics"]}
    assert "## " in client.get("/api/help/approvals").json()["body"]
    assert client.get("/api/help/nothing-here").status_code == 404


def test_tool_is_registered_read_only_and_instructions_stay_short(tmp_path) -> None:
    from app.mcp_server import _ASSISTANT_TOOL_NAMES, create_mcp_server

    mcp, registry = create_mcp_server(PlatformStore(tmp_path / "platform.db"))
    definition = registry.get_definition("help.get")
    assert definition.read_only and "help.get" in _ASSISTANT_TOOL_NAMES
    assert registry.invoke("help.get", _actor("system:read"), {"topic": "projects"})["topic"]["id"] == "projects"
    with pytest.raises(PlatformOperationError):
        registry.invoke("help.get", _actor("jobs:read"), {})
    assert len(mcp.instructions) < 1800 and "help.get" in mcp.instructions
    uris = {str(resource.uri) for resource in mcp._resource_manager.list_resources()}
    assert "lynewright-help://approvals" in uris


def test_the_container_image_includes_the_topics() -> None:
    assert "COPY docs/help ./help" in (ROOT / "backend" / "Containerfile").read_text(encoding="utf-8")


# UTF-8 text that was once read as Windows-1252 and saved again, and lost characters.
_BROKEN_TEXT = re.compile(
    "\u00e2[\u0080-\u00bf\u20ac\u2020\u2122\u0153\u02c6\u2030]"
    "|[\u00c2\u00c3][\u0080-\u00bf]|\u00f0\u0178|\ufffd"
)
_TEXT_SUFFIXES = {".md", ".txt", ".ts", ".tsx", ".css", ".json", ".svg"}


def test_docs_and_dashboard_have_no_broken_characters() -> None:
    broken = []
    for folder in (ROOT / "docs", ROOT / "frontend" / "src"):
        for path in sorted(folder.rglob("*")):
            if not path.is_file() or path.suffix not in _TEXT_SUFFIXES:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                broken.append(f"{path.relative_to(ROOT).as_posix()}: not UTF-8")
                continue
            broken += [
                f"{path.relative_to(ROOT).as_posix()}:{number}"
                for number, line in enumerate(text.split("\n"), 1) if _BROKEN_TEXT.search(line)
            ]
    assert not broken, "Broken characters:\n" + "\n".join(broken)
