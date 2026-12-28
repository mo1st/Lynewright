"""Scheduled line-action payloads: {{due_date}}, {{due_at}}, {{triggered_at}}."""
from __future__ import annotations

import pytest

from app.services import operator_automation as oa
from app.services.platform_services import PlatformValidationError


def test_due_date_uses_schedule_timezone():
    # 05:30 UTC on the 19th is 06:30 on the 19th in Paris (UTC+1)...
    values = oa.line_payload_values({"triggered_at": "2026-11-19T05:30:00+00:00", "due_at": "2026-11-19T05:00:00+00:00"},
                                    {"kind": "daily", "time": "06:00", "timezone": "America/New_York"})
    assert values == {"due_date": "2026-11-19", "due_at": "2026-11-19T05:00:00+00:00",
                      "triggered_at": "2026-11-19T05:30:00+00:00"}
    # ...and 23:30 UTC is already the next day in Tokyo.
    assert oa.line_payload_values({"due_at": "2026-11-19T23:30:00+00:00"}, {"timezone": "Asia/Tokyo"})["due_date"] == "2026-11-20"


def test_render_replaces_nested_strings_only():
    values = {"due_date": "2026-11-19", "due_at": "A", "triggered_at": "B"}
    payload = {"topic_key": "daily-{{ due_date }}", "n": 3, "tags": ["{{due_at}}", True], "deep": {"t": "{{triggered_at}}"}}
    assert oa.render_line_payload(payload, values) == {
        "topic_key": "daily-2026-11-19", "n": 3, "tags": ["A", True], "deep": {"t": "B"}}


def test_event_trigger_falls_back_to_triggered_at():
    values = oa.line_payload_values({"triggered_at": "2026-11-19T10:00:00+00:00"}, None)
    assert values["due_at"] == values["triggered_at"] and values["due_date"] == "2026-11-19"


class _Lines:
    def __init__(self, *_a, **_k):
        pass

    def get_line(self, _line_id):
        return {"enabled": True}


def _service():
    service = object.__new__(oa.OperatorAutomationService)
    service.store = None
    service.tenant_id = "t"
    return service


def test_unknown_placeholder_is_rejected_on_save(monkeypatch):
    monkeypatch.setattr("app.services.line_engine.ProductionLineStore", _Lines)
    with pytest.raises(PlatformValidationError, match=r"\{\{due_day\}\}"):
        _service()._validate_action({"line_id": "line_1", "payload": {"key": "x-{{due_day}}"}})
    assert '"line_id": "line_1"' in _service()._validate_action(
        {"line_id": "line_1", "payload": {"key": "x-{{due_date}}", "at": "{{due_at}} {{triggered_at}}"}})
