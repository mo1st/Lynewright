"""Read public JSON feeds and keep only the fields a line asks for.

The workspace-tools ``fetch_pages`` operation keeps the first 6,000 characters of a page's text and refuses bodies over
1 MB, which is right for articles but useless for a data feed such as a day's event listing (hundreds of KB of
JSON, the useful part spread over every item). This operation runs in the API process, reads up to four feeds of up
to 5 MB each, and returns a small projection: for each feed, the array at ``items_path`` with only ``fields``
(dotted paths, numeric parts index lists) per item.

A feed that cannot be read never fails the stage by default (``on_error`` "empty"): its source entry carries
``ok: false``, the reason and no items, so the line can fall back to something else. ``on_error`` "fail" makes any
unreadable feed fail the stage instead.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable

from app.services.platform_services import PlatformValidationError


MAX_URLS = 4
MAX_BYTES_LIMIT = 5_000_000
DEFAULT_MAX_BYTES = 2_000_000
TIMEOUT_LIMIT_S = 12.0
DEFAULT_TIMEOUT_S = 10.0
BUDGET_S = 26.0                 # the host stops a bundled operation at 30 s by default; keep headroom
MAX_FIELDS = 24
MAX_ITEMS_LIMIT = 500
DEFAULT_MAX_ITEMS = 200
MAX_STRING = 300
USER_AGENT = "Mozilla/5.0 (compatible; Lynewright-feed/1.0)"
_PATH = re.compile(r"^[A-Za-z0-9_$@-]+(?:\.[A-Za-z0-9_$@-]+)*$")
_ITEMS_PATH = re.compile(r"^(?:[A-Za-z0-9_$@-]+|\*)(?:\.(?:[A-Za-z0-9_$@-]+|\*))*$")
_FIELD_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
_PATH_SCHEMA = {"type": "string", "maxLength": 200}


def _walk(value: Any, path: str) -> Any:
    """Follow a dotted path; numeric parts index lists. Missing -> None. '' -> the value itself."""
    if not path:
        return value
    for part in path.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        elif isinstance(value, list) and part.lstrip("-").isdigit():
            i = int(part)
            value = value[i] if -len(value) <= i < len(value) else None
        else:
            return None
        if value is None:
            return None
    return value


def _collect(value: Any, path: str) -> Any:
    """items_path lookup; a '*' part takes every element of a list and flattens the lists found under it
    ('groups.*.sections.*.events'). Returns a list, or None when the path does not lead to lists."""
    if "*" not in path.split("."):
        return _walk(value, path)
    head, _, rest = path.partition("*")
    base = _walk(value, head.rstrip("."))
    if not isinstance(base, list):
        return None
    rest = rest.lstrip(".")
    out: list[Any] = []
    for element in base:
        found = _collect(element, rest) if rest else element
        if isinstance(found, list) and rest:
            out.extend(found)
        elif not rest:
            out.append(found)
    return out


def _scalar(value: Any) -> Any:
    if isinstance(value, bool) or value is None or isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        return value[:MAX_STRING]
    return None                 # objects and lists are not copied: ask for a deeper path


def _check_path(name: str, path: Any, *, allow_empty: bool, wildcard: bool = False) -> str:
    pattern = _ITEMS_PATH if wildcard else _PATH
    if not isinstance(path, str) or (path == "" and not allow_empty) or (path and not pattern.fullmatch(path)):
        raise PlatformValidationError(f"{name} must be a dotted path such as 'events' or 'sessions.0.date'.")
    return path


class JsonFeed:
    operation_schemas = {
        "fetch_json": {
            "type": "object",
            "properties": {
                "urls": {"type": "array", "minItems": 1, "maxItems": MAX_URLS,
                         "items": {"type": "string", "format": "uri", "maxLength": 2048}},
                "items_path": _PATH_SCHEMA,
                "fields": {"type": "object", "minProperties": 1, "maxProperties": MAX_FIELDS,
                           "additionalProperties": _PATH_SCHEMA},
                "max_items": {"type": "integer", "minimum": 1, "maximum": MAX_ITEMS_LIMIT},
                "max_bytes": {"type": "integer", "minimum": 1000, "maximum": MAX_BYTES_LIMIT},
                "timeout_seconds": {"type": "number", "minimum": 1, "maximum": TIMEOUT_LIMIT_S},
                "on_error": {"type": "string", "enum": ["empty", "fail"]},
            },
            "required": ["urls", "fields"],
            "additionalProperties": False,
            "caller_capability": "network:use",
            "read_only": False,
            "risk_class": "SAFE_OPERATION",
            "description": (
                "Read up to 4 public JSON feeds (https, up to 5 MB each) and keep only the requested fields: for each "
                "feed, the array at items_path (dotted path, '' = the document itself, a '*' part flattens every "
                "element of a list: 'groups.*.events') with fields {name: dotted "
                "path} per item (numeric parts index lists; only text, numbers, true/false and null are copied; "
                "text is cut at 300 characters). Returns sources[{url, ok, status_code, item_count, items, "
                "items_truncated, body_sha256, error}], items (all feeds, each with source index), and artifacts[0] "
                "= feed.json with the same content. By default (on_error 'empty') an unreadable feed is reported in "
                "its source entry and the stage still succeeds; on_error 'fail' fails the stage instead."),
        },
    }

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock

    def invoke(self, sdk: Any, operation: str, payload: dict[str, Any], *, invocation_context: Any = None) -> dict[str, Any]:
        if operation != "fetch_json":
            raise PlatformValidationError("Unsupported JSON feed operation.")
        urls = payload.get("urls")
        if not isinstance(urls, list) or not 1 <= len(urls) <= MAX_URLS:
            raise PlatformValidationError(f"urls must list 1 to {MAX_URLS} feeds.")
        for url in urls:
            if not isinstance(url, str) or not url.startswith("https://") or len(url) > 2048:
                raise PlatformValidationError("Every feed URL must be an https:// address.")
        items_path = _check_path("items_path", payload.get("items_path", ""), allow_empty=True, wildcard=True)
        fields = payload.get("fields")
        if not isinstance(fields, dict) or not 1 <= len(fields) <= MAX_FIELDS:
            raise PlatformValidationError(f"fields must name 1 to {MAX_FIELDS} fields.")
        for name, path in fields.items():
            if not _FIELD_NAME.fullmatch(str(name)):
                raise PlatformValidationError("Field names must be short identifiers such as 'title' or 'start_time'.")
            _check_path(f"fields.{name}", path, allow_empty=False)
        max_items = int(payload.get("max_items", DEFAULT_MAX_ITEMS))
        max_bytes = int(payload.get("max_bytes", DEFAULT_MAX_BYTES))
        timeout = float(payload.get("timeout_seconds", DEFAULT_TIMEOUT_S))
        on_error = payload.get("on_error", "empty")
        if not 1 <= max_items <= MAX_ITEMS_LIMIT or not 1000 <= max_bytes <= MAX_BYTES_LIMIT \
                or not 1 <= timeout <= TIMEOUT_LIMIT_S or on_error not in ("empty", "fail"):
            raise PlatformValidationError("max_items, max_bytes, timeout_seconds or on_error is out of range.")

        started = self._clock()
        sources: list[dict[str, Any]] = []
        all_items: list[dict[str, Any]] = []
        for index, url in enumerate(urls):
            entry: dict[str, Any] = {"url": url, "ok": False, "status_code": None, "item_count": 0, "items": [],
                                     "items_truncated": False, "body_sha256": None, "error": None}
            left = BUDGET_S - (self._clock() - started)
            if left < 2:
                entry["error"] = "skipped: the time budget for this step ran out"
            else:
                self._read(sdk, url, entry, items_path, fields, max_items, max_bytes, min(timeout, left - 1))
            if not entry["ok"] and on_error == "fail":
                raise PlatformValidationError(f"Feed {index + 1} could not be read: {entry['error']}")
            for item in entry["items"]:
                all_items.append(dict(item, source=index))
            sources.append(entry)

        document = {"sources": sources, "items": all_items}
        body = json.dumps(document, ensure_ascii=False, sort_keys=True).encode("utf-8")
        media = sdk.media.upload_artifact(name="feed.json", content_type="application/json", body=body)
        return {
            "sources": sources,
            "items": all_items,
            "ok_count": sum(1 for s in sources if s["ok"]),
            "artifacts": [{"artifact_id": media["media_id"], "sha256": hashlib.sha256(body).hexdigest(),
                           "bytes": len(body)}],
        }

    @staticmethod
    def _read(sdk: Any, url: str, entry: dict[str, Any], items_path: str, fields: dict[str, str],
              max_items: int, max_bytes: int, timeout: float) -> None:
        try:
            response = sdk.http.request(url, method="GET", headers={"User-Agent": USER_AGENT,
                                                                    "Accept": "application/json"},
                                        max_bytes=max_bytes, timeout_seconds=timeout)
        except Exception as exc:  # network, size limit, refused address: reported, not raised
            entry["error"] = ("request failed: %s" % (str(exc) or type(exc).__name__))[:300]
            return
        status = int(response.get("status_code") or 0)
        entry["status_code"] = status
        raw = bytes(response.get("body") or b"")
        entry["body_sha256"] = hashlib.sha256(raw).hexdigest()
        if status != 200:
            entry["error"] = f"HTTP {status}"
            return
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            entry["error"] = "the answer is not JSON"
            return
        found = _collect(document, items_path)
        if not isinstance(found, list):
            entry["error"] = "items_path does not point to a list"
            return
        rows = [{name: _scalar(_walk(item, path)) for name, path in fields.items()} for item in found[:max_items]]
        entry.update(ok=True, item_count=len(found), items=rows, items_truncated=len(found) > max_items)


__all__ = ["JsonFeed"]
