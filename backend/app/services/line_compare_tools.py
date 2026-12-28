"""Read-only MCP tool ``lines.compare``: exactly what is different between two production lines."""
from __future__ import annotations

from typing import Any

from app.services.platform_capabilities import CapabilityActor


def register_line_compare_tools(runtime: Any) -> None:
    def compare(actor: CapabilityActor, args: dict[str, Any]) -> dict[str, Any]:
        from app.services.assistant_tools import _line_for_project, _project
        from app.services.automation_plans import definition_sha256
        from app.services.clear_messages import line_changes
        from app.services.json_edits import change_page, changes
        from app.services.line_engine import ProductionLineEngine

        tenant_id, project_id = _project(actor, str(args.get("project_id") or ""))
        engine = ProductionLineEngine(runtime.store, tenant_id=tenant_id)
        line, base = (_line_for_project(engine, str(args.get(key) or ""), project_id) for key in ("line_id", "base_line_id"))
        old, new = base["definition"], line["definition"]
        return {
            "project_id": project_id,
            **{key: {"id": item["id"], "name": item["name"], "version": item["version"], "enabled": item["enabled"],
                     "definition_sha256": definition_sha256(item["definition"])} for key, item in (("base", base), ("line", line))},
            "summary": line_changes(old, new),
            **change_page(changes(old, new), offset=max(0, int(args.get("offset") or 0)),
                          limit=max(1, min(int(args.get("limit") or 40), 100))),
        }

    from app.services.assistant_tools import _tool

    line = {"type": "string", "minLength": 1, "maxLength": 160}
    _tool(runtime, "lines.compare", "lines:read",
          "Show exactly what is different between two lines, field by field, without reading either in full: from base_line_id "
          "(for example the version in use) to line_id. Long values are cut with a visible mark. Changes nothing.",
          compare, {"type": "object", "additionalProperties": False, "required": ["line_id", "base_line_id"], "properties": {
              "line_id": line | {"description": "The new version, from lines.list."},
              "base_line_id": line | {"description": "The version to compare it with."},
              "offset": {"type": "integer", "minimum": 0, "default": 0, "description": "next_offset of the previous reply."},
              "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 40},
              "project_id": {"type": "string", "description": "Optional authorized project ID."}}}, read_only=True)


__all__ = ["register_line_compare_tools"]
