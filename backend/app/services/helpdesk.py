"""Help topics: one markdown file per topic, read by people and assistants alike.

A topic is a ``*.md`` file in the help folder with a front matter block
(``id``, ``title``, ``summary``, ``order``, ``keywords``). Adding a file adds a
topic; no code changes. The folder is ``LYNEWRIGHT_HELPDIR`` when set, else the
copy next to the application (container images) or ``docs/help`` in a checkout.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any

from app.services.platform_services import PlatformNotFoundError, PlatformValidationError
from app.services.tool_models import CoreToolDefinition

LOGGER = logging.getLogger(__name__)

MAX_TOPIC_BYTES = 64 * 1024
MAX_QUERY_CHARS = 500
MISSING_MESSAGE = (
    "Help pages are not available on this server. "
    "Ask the person who installed Lynewright to add the docs/help folder."
)
_TOPIC_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_WORDS = re.compile(r"\w+")
_STOP_WORDS = frozenset(
    "a an and are be can did do does for how i in is it me my of on or so that the this to "
    "what when where which why with you your".split()
)


def topic_folder() -> Path | None:
    """The folder that holds the topic files, or None when there is none."""
    configured = os.getenv("LYNEWRIGHT_HELPDIR", "").strip()
    if configured:
        return Path(configured) if Path(configured).is_dir() else None
    here = Path(__file__).resolve()
    for candidate in (here.parents[2] / "help", here.parents[3] / "docs" / "help"):
        if candidate.is_dir():
            return candidate
    return None


def _parse_topic(text: str) -> dict[str, Any] | None:
    lines = text.lstrip("\ufeff").replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    meta: dict[str, str] = {}
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            body = "\n".join(lines[index + 1:]).strip()
            break
        key, separator, value = line.partition(":")
        if separator:
            meta[key.strip().lower()] = value.strip()
    else:
        return None
    topic_id, title = meta.get("id", ""), meta.get("title", "")
    if not _TOPIC_ID.fullmatch(topic_id) or not title or not body:
        return None
    try:
        order = int(meta.get("order", ""))
    except ValueError:
        order = 1000
    return {
        "id": topic_id, "title": title, "summary": meta.get("summary", ""), "order": order,
        "keywords": [word.strip() for word in meta.get("keywords", "").split(",") if word.strip()],
        "body": body,
    }


def load_topics() -> list[dict[str, Any]]:
    """All readable topics in display order. A broken file is skipped and logged."""
    folder = topic_folder()
    if folder is None:
        return []
    topics: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("*.md")):
        try:
            if path.stat().st_size > MAX_TOPIC_BYTES:
                raise ValueError("too large")
            topic = _parse_topic(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            topic = None
        if topic is None or topic["id"] in topics:
            LOGGER.warning("Help file %s was skipped.", path.name)
            continue
        topics[topic["id"]] = topic
    return sorted(topics.values(), key=lambda item: (item["order"], item["id"]))


def card(topic: dict[str, Any]) -> dict[str, Any]:
    return {key: topic[key] for key in ("id", "title", "summary", "order", "keywords")}


def _terms(text: str) -> set[str]:
    words = (word for word in _WORDS.findall(text.casefold()) if word not in _STOP_WORDS)
    # Plain plural handling, so "approvals" finds "approval".
    return {word[:-1] if len(word) > 3 and word.endswith("s") else word for word in words}


def search_topics(query: str, topics: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Topics that share words with the question, best first."""
    wanted = _terms(query)
    scored = []
    for topic in topics:
        score = sum(
            weight * len(wanted & _terms(text))
            for weight, text in (
                (5, " ".join(topic["keywords"])), (4, topic["title"]),
                (2, topic["summary"]), (1, topic["body"]),
            )
        )
        if score:
            scored.append((score, topic))
    return [topic for _, topic in sorted(scored, key=lambda item: (-item[0], item[1]["order"]))]


def get_help(topic: str = "", query: str = "") -> dict[str, Any]:
    topics = load_topics()
    if not topics:
        return {"topics": [], "message": MISSING_MESSAGE}
    if topic:
        for item in topics:
            if item["id"] == topic:
                return {"topic": {**card(item), "body": item["body"]}}
        raise PlatformNotFoundError(
            "There is no help topic with that name. Call help.get without arguments to see the list."
        )
    if query:
        if len(query) > MAX_QUERY_CHARS:
            raise PlatformValidationError(f"Keep the question under {MAX_QUERY_CHARS} characters.")
        found = search_topics(query, topics)
        if found:
            best = found[0]
            return {"topic": {**card(best), "body": best["body"]},
                    "related": [card(item) for item in found[1:4]]}
        return {"topics": [card(item) for item in topics],
                "message": "No topic matches that question. These are all the topics."}
    return {"topics": [card(item) for item in topics]}


def register_helpdesk(registry: Any) -> None:
    def get_tool(actor: Any, args: dict[str, Any]) -> dict[str, Any]:
        return get_help(str(args.get("topic") or "").strip(), str(args.get("query") or "").strip())

    registry.register_tool(CoreToolDefinition(
        name="help.get", capability="system:read", handler=get_tool, read_only=True,
        destructive=False,
        description=(
            "Short help for Lynewright in plain English: waiting items, approvals, failed runs, "
            "AI provider limits, runners and storage, projects, safe changes, publishing, new lines "
            "and adding software. Without arguments it lists the topics; give topic for one, or "
            "query to find the best match for a question."
        ),
        input_schema={"type": "object", "additionalProperties": False, "properties": {
            "topic": {"type": "string", "description": "A topic id from the list."},
            "query": {"type": "string", "maxLength": MAX_QUERY_CHARS,
                      "description": "What the person asked, in their words."},
        }},
    ))


def register_helpdesk_resources(mcp: Any) -> None:
    """Offer each topic as a read-only MCP resource too."""
    from mcp.server.fastmcp.resources import FunctionResource

    for topic in load_topics():
        def read(topic_id: str = topic["id"]) -> str:
            return str(get_help(topic=topic_id)["topic"]["body"])

        mcp.add_resource(FunctionResource(
            uri=f"lynewright-help://{topic['id']}", name=topic["title"],
            description=topic["summary"], mime_type="text/markdown", fn=read,
        ))
