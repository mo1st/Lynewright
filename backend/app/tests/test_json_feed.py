"""Built-in JSON feed reader: projection, limits, and failures that never fail the stage by default."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from app.integrations.json_feed.manifest import JSON_FEED_MANIFEST
from app.integrations.json_feed.provider import BUDGET_S, JsonFeed
from app.services.platform_services import PlatformValidationError

FIXTURES = {"calendars": [{"name": "x"}], "events": [
    {"date": "2026-01-10T15:00Z", "name": "Budget review",
     "sessions": [{"status": {"type": {"state": "pre"}}, "places": [
         {"role": "main", "room": {"displayName": "Room A"}},
         {"role": "spare", "room": {"displayName": "Room B"}}]}],
     "big": {"nested": [1, 2, 3]}},
    {"date": "2026-01-10T09:30Z", "name": "Team meeting", "sessions": [
        {"status": {"type": {"state": "in"}}, "places": []}]},
]}
FIELDS = {"start": "date", "name": "name", "state": "sessions.0.status.type.state",
          "room": "sessions.0.places.0.room.displayName", "big": "big"}


def make_sdk(answers):
    """answers: url -> (status, body bytes) or an Exception to raise."""
    calls, uploads = [], []

    def request(url, **kw):
        calls.append((url, kw))
        a = answers[url]
        if isinstance(a, Exception):
            raise a
        return {"status_code": a[0], "body": a[1], "headers": {}}

    sdk = SimpleNamespace(
        http=SimpleNamespace(request=request),
        media=SimpleNamespace(upload_artifact=lambda *, name, content_type, body:
                              uploads.append((name, content_type, body)) or {"media_id": "med_feed"}),
    )
    return sdk, calls, uploads


def test_projection_keeps_only_requested_scalar_fields():
    url = "https://feed.example/events?dates=20260110"
    sdk, calls, uploads = make_sdk({url: (200, json.dumps(FIXTURES).encode())})
    out = JsonFeed().invoke(sdk, "fetch_json", {"urls": [url], "items_path": "events", "fields": FIELDS})
    src = out["sources"][0]
    assert src["ok"] and src["item_count"] == 2 and not src["items_truncated"] and src["error"] is None
    assert src["items"][0] == {"start": "2026-01-10T15:00Z", "name": "Budget review", "state": "pre",
                               "room": "Room A", "big": None}          # objects are never copied
    assert src["items"][1]["room"] is None                                 # missing path -> None
    assert out["items"][0]["source"] == 0 and out["ok_count"] == 1
    name, ctype, body = uploads[0]
    assert (name, ctype) == ("feed.json", "application/json")
    assert json.loads(body) == {"sources": out["sources"], "items": out["items"]}
    assert out["artifacts"] == [{"artifact_id": "med_feed", "sha256": hashlib.sha256(body).hexdigest(),
                                 "bytes": len(body)}]
    kw = calls[0][1]
    assert kw["method"] == "GET" and kw["max_bytes"] == 2_000_000 and "User-Agent" in kw["headers"]


def test_unreadable_feeds_are_reported_and_the_stage_succeeds():
    a, b, c, d = ("https://a.example/x", "https://b.example/x", "https://c.example/x", "https://d.example/x")
    sdk, _, _ = make_sdk({a: (503, b"busy"), b: (200, b"<html>not json"), c: RuntimeError("body too large"),
                          d: (200, json.dumps({"events": {"not": "a list"}}).encode())})
    out = JsonFeed().invoke(sdk, "fetch_json", {"urls": [a, b, c, d], "items_path": "events", "fields": FIELDS})
    errors = [s["error"] for s in out["sources"]]
    assert [s["ok"] for s in out["sources"]] == [False] * 4 and out["items"] == [] and out["ok_count"] == 0
    assert errors[0] == "HTTP 503" and errors[1] == "the answer is not JSON"
    assert "body too large" in errors[2] and errors[3] == "items_path does not point to a list"


def test_on_error_fail_fails_the_stage():
    url = "https://a.example/x"
    sdk, _, uploads = make_sdk({url: (404, b"")})
    with pytest.raises(PlatformValidationError, match="Feed 1"):
        JsonFeed().invoke(sdk, "fetch_json", {"urls": [url], "fields": {"n": "name"}, "on_error": "fail"})
    assert uploads == []


def test_max_items_and_string_cut():
    url = "https://a.example/x"
    rows = [{"name": "x" * 1000} for _ in range(5)]
    sdk, _, _ = make_sdk({url: (200, json.dumps(rows).encode())})
    out = JsonFeed().invoke(sdk, "fetch_json", {"urls": [url], "fields": {"n": "name"}, "max_items": 3})
    src = out["sources"][0]
    assert src["item_count"] == 5 and len(src["items"]) == 3 and src["items_truncated"]
    assert len(src["items"][0]["n"]) == 300


def test_time_budget_skips_remaining_feeds():
    t = iter([0.0, 0.0, BUDGET_S, BUDGET_S])
    a, b = "https://a.example/x", "https://b.example/x"
    sdk, calls, _ = make_sdk({a: (200, b"[]"), b: (200, b"[]")})
    out = JsonFeed(clock=lambda: next(t)).invoke(sdk, "fetch_json", {"urls": [a, b], "fields": {"n": "name"}})
    assert [c[0] for c in calls] == [a] and out["sources"][1]["error"].startswith("skipped")


@pytest.mark.parametrize("payload", [
    {"urls": [], "fields": {"n": "name"}},
    {"urls": ["http://plain.example/x"], "fields": {"n": "name"}},
    {"urls": ["https://a.example/%d" % i for i in range(5)], "fields": {"n": "name"}},
    {"urls": ["https://a.example/x"], "fields": {}},
    {"urls": ["https://a.example/x"], "fields": {"bad name": "name"}},
    {"urls": ["https://a.example/x"], "fields": {"n": "a..b"}},
    {"urls": ["https://a.example/x"], "fields": {"n": "name"}, "items_path": "a b"},
    {"urls": ["https://a.example/x"], "fields": {"n": "name"}, "max_bytes": 50_000_000},
    {"urls": ["https://a.example/x"], "fields": {"n": "name"}, "on_error": "ignore"},
])
def test_invalid_input_is_refused(payload):
    sdk, calls, _ = make_sdk({})
    with pytest.raises(PlatformValidationError):
        JsonFeed().invoke(sdk, "fetch_json", payload)
    assert calls == []


def test_manifest_compiles_with_one_operation():
    from app.services.integration_definition_compiler import IntegrationDefinitionCompiler
    from app.services.integration_lifecycle import IntegrationActivationContext

    result = IntegrationDefinitionCompiler().compile(
        {"id": JSON_FEED_MANIFEST["id"], "manifest": JSON_FEED_MANIFEST, "source": "bundled"})
    assert result.definition is not None, result.reason
    registered = []

    class Registry:
        def register(self, **kwargs):
            registered.append(kwargs)
            return SimpleNamespace(dispose=lambda: None)

    result.definition.activate(IntegrationActivationContext(
        integration_id=JSON_FEED_MANIFEST["id"], configuration={}, contributions=Registry()))
    services = [item for item in registered if (item.get("metadata") or {}).get("operation_schemas")]
    assert list(services[0]["metadata"]["operation_schemas"]) == ["fetch_json"]


def test_wildcard_items_path_flattens_nested_lists():
    url = "https://a.example/x"
    doc = {"groups": [{"subgroups": [{"events": [{"room": {"fullName": "Room A"}}]},
                                      {"events": [{"room": {"fullName": "Room B"}}]}]},
                      {"subgroups": [{"events": [{"room": {"fullName": "Room C"}}]}]},
                      {"subgroups": "broken"}]}
    sdk, _, _ = make_sdk({url: (200, json.dumps(doc).encode())})
    out = JsonFeed().invoke(sdk, "fetch_json", {"urls": [url], "items_path": "groups.*.subgroups.*.events",
                                                "fields": {"room": "room.fullName"}})
    assert [i["room"] for i in out["items"]] == ["Room A", "Room B", "Room C"]
    assert out["sources"][0]["item_count"] == 3
    with pytest.raises(PlatformValidationError):
        JsonFeed().invoke(sdk, "fetch_json", {"urls": [url], "fields": {"room": "a.*.b"}})
