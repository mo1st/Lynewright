"""Staging reader check. Run inside a throwaway container from the staging image as user 1000
(host uid 100999), with /run/lw-vps-reader-staging mounted read-only at /run/lw-vps-reader.
Prints only result codes, never file contents."""
from __future__ import annotations

import sys

sys.path.insert(0, "/lynewright/backend")
from app.services.vps_access.reader_client import ReaderClientError, request  # noqa: E402

SOCKET = "/run/lw-vps-reader/reader.sock"
ACTOR = {"client_id": "g6-staging-check", "tenant_id": "staging"}


def call(op: str, args: dict) -> tuple[object, object, dict]:
    try:
        response = request(SOCKET, op, ACTOR, args)
    except ReaderClientError as exc:
        return "client_error", str(exc), {}
    return response.get("ok"), response.get("code"), response.get("data") or {}


checks = []
ok, code, data = call("projects.list", {})
ids = sorted(p.get("project_id") for p in data.get("projects", []))
checks.append(("projects are staging+fixture only", ok is True and ids == ["lynewright-staging", "validation-fixture"], ids))
ok, code, data = call("files.list", {"project": "lynewright-staging", "prefix": "", "limit": 50})
checks.append(("list staging root", ok is True, code))
ok, code, _ = call("files.read", {"project": "lynewright-staging", "path": "docker-compose.yml"})
checks.append(("read staging docker-compose.yml", ok is True, code))
ok, code, _ = call("files.read", {"project": "lynewright-staging", "path": ".env"})
checks.append(("staging .env denied", code == "denied_name", code))
ok, code, _ = call("files.list", {"project": "lynewright-production", "prefix": ""})
checks.append(("production unknown", code == "unknown_project", code))
ok, code, data = call("logs.tail", {"project": "lynewright-staging", "service": "lynewright-staging_api_1"})
checks.append(("staging api logs", ok is True, code))
ok, code, _ = call("files.read", {"project": "validation-fixture", "path": "canary.txt"})
checks.append(("fixture canary readable", ok is True, code))
for name, passed, detail in checks:
    print("PASS" if passed else "FAIL", name, detail)
print("SUMMARY", "PASS" if all(p for _, p, _ in checks) else "FAIL")
