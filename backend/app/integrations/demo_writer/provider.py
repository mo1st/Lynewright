"""Small deterministic operation provider used by the demo line."""
from __future__ import annotations

from typing import Any


# Invented measurements for the page-check demo.
_SAMPLE_PAGES = (
    ("/", 1.1, "Nothing to improve."),
    ("/products", 4.8, "Twelve pictures are larger than they are shown."),
    ("/blog", 1.6, "Nothing to improve."),
    ("/contact", 3.2, "A map loads before the text."),
    ("/checkout", 5.4, "Three scripts block the first view."),
)


class DemoWriter:
    operation_schemas = {
        "list": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "caller_capability": "system:read",
            "read_only": True,
            "risk_class": "READ_ONLY",
            "purpose": "development_example",
            "description": "Development example only. Return a fixed list for local workflow demonstrations.",
        },
        "process": {
            "type": "object",
            "properties": {"value": {"type": "string", "minLength": 1}},
            "required": ["value"],
            "additionalProperties": False,
            "caller_capability": "system:read",
            "read_only": True,
            "risk_class": "READ_ONLY",
            "purpose": "development_example",
            "description": "Development example only. Process one value; the demonstration includes one recoverable failure.",
        },
        "check_pages": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
            "caller_capability": "system:read",
            "read_only": True,
            "risk_class": "READ_ONLY",
            "purpose": "development_example",
            "description": "Development example only. Return fixed sample measurements of five web pages; nothing is fetched.",
        },
        "write": {
            "type": "object",
            "properties": {"topic": {"type": "string", "minLength": 1}},
            "required": ["topic"],
            "additionalProperties": False,
            "caller_capability": "system:read",
            "read_only": True,
            "risk_class": "READ_ONLY",
            "purpose": "development_example",
            "description": "Development example only. Write a deterministic short note about a topic.",
        },
    }

    def __init__(self) -> None:
        self.tone = "plain"
        self._failed_once: set[str] = set()

    def configure(self, configuration: dict[str, Any]) -> None:
        settings = configuration.get("settings") if isinstance(configuration, dict) else None
        tone = str(settings.get("tone") or "plain") if isinstance(settings, dict) else "plain"
        self.tone = tone if tone in {"plain", "friendly"} else "plain"

    def invoke(
        self, operation: str, payload: dict[str, Any], *, invocation_context: Any = None,
    ) -> dict[str, Any]:
        del invocation_context
        if operation == "list":
            return {"items": [{"value": "first"}, {"value": "retry-once"}, {"value": "last"}]}
        if operation == "check_pages":
            return {"pages": [
                {"page": page, "seconds": seconds, "finding": f"Loads in {seconds} seconds. {cause}"}
                for page, seconds, cause in _SAMPLE_PAGES
            ]}
        if operation == "process":
            value = str(payload.get("value") or "")
            if not value:
                raise ValueError("A value is required.")
            if value == "retry-once" and value not in self._failed_once:
                self._failed_once.add(value)
                raise RuntimeError("Planned one-time failure; retry this item.")
            return {"value": value, "processed": True}
        if operation != "write":
            raise ValueError("Unsupported demo writer operation.")
        topic = str(payload.get("topic") or "").strip()
        if not topic:
            raise ValueError("A topic is required.")
        text = (
            f"Here's a friendly note about {topic}: small, steady steps make progress easier to see."
            if self.tone == "friendly"
            else f"A practical note about {topic}: small, steady steps make progress easier to measure."
        )
        return {"topic": topic, "tone": self.tone, "text": text}
