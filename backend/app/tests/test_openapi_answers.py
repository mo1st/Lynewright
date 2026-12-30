from __future__ import annotations

from app.services.integration_openapi import _ANSWER_FIELDS, IntegrationOpenAPIClient


def _client(schema: dict, schemas: dict | None = None, status: str = "200") -> IntegrationOpenAPIClient:
    return IntegrationOpenAPIClient({"openapi": "3.0.3", "info": {"title": "Shop", "version": "1"}, "paths": {"/orders": {"get": {
        "operationId": "orders", "responses": {"404": {"description": "None"}, status: {"description": "Good", "content": {"application/json": {"schema": schema}}}}}}},
        "components": {"schemas": schemas or {}}}, None)  # type: ignore[arg-type]


def test_references_are_followed_and_rules_are_left_out() -> None:
    order = {"allOf": [{"$ref": "#/components/schemas/Base"}], "properties": {"total": {"type": "number", "minimum": 3}}}
    client = _client({"type": "array", "items": {"$ref": "#/components/schemas/Order"}},
                     {"Order": order, "Base": {"type": "object", "required": ["id"], "properties": {"id": {"type": "string"}}}}, "201")
    assert client.answer_schema("orders") == {"type": "array", "items": {
        "type": "object", "properties": {"id": {"type": "string"}, "total": {"type": "number"}}}}


def test_an_answer_that_holds_itself_ends() -> None:
    client = _client({"$ref": "#/components/schemas/Node"}, {"Node": {"properties": {"name": {"type": "string"}, "child": {"$ref": "#/components/schemas/Node"}}}})
    shape, depth = client.answer_schema("orders"), 0
    while shape:
        shape, depth = shape.get("properties", {}).get("child"), depth + 1
    assert 3 < depth < 10


def test_a_very_wide_answer_is_cut_and_an_unknown_one_is_none() -> None:
    wide = _client({"type": "object", "properties": {f"field{number}": {"type": "string"} for number in range(_ANSWER_FIELDS * 2)}})
    assert len(wide.answer_schema("orders")["properties"]) == _ANSWER_FIELDS
    assert _client({"$ref": "#/components/schemas/Missing"}).answer_schema("orders") is None
    assert _client({}).answer_schema("orders") is None
