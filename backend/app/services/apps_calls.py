"""Requests to a running app. The helper fetches each one, so an app needs no open port anywhere.

A request is handed out once. When its answer does not come in time nobody can know whether the app acted
on it, so it is never sent a second time by itself.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Iterable
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import time
from typing import Any
from urllib.parse import quote, quote_plus, urlencode, urlsplit

from execution_contracts.apps import MAX_CALL_BYTES, AppAnswer, AppCall
from pydantic import ValidationError

from app.config import get_settings
from app.services.apps_store import (
    app_row, clean_text, command_hashes, commands_of, data_folder, dump, ensure_schema, is_silent, known_secrets, load, new_id, plan_of, redact,
    require_enabled, setting, version_row,
)
from app.services.integration_deployments import DISABLED_WORKERS
from app.services.platform_services import (
    PlatformConflictError, PlatformNotFoundError, PlatformOperationError, PlatformStore, PlatformValidationError,
)
from app.services.work_watch import change_listener, pending_probe, signal_change

CALL_PROBE = pending_probe("SELECT helper_id AS key,id AS token FROM app_calls WHERE state='queued' ORDER BY id", DISABLED_WORKERS)
ENDPOINT = r"lynewright-app://(app_[a-f0-9]{24})"
INLINE_BYTES = 256_000
MAX_JSON_BYTES = 480_000
_METHODS = {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}
# Hop-by-hop headers and those that the helper itself decides.
_OWN_HEADERS = {"host", "connection", "content-length", "transfer-encoding", "keep-alive", "upgrade", "te", "trailer", "proxy-authorization",
                "proxy-connection", "accept-encoding"}
_TEXT = ("text/", "application/json", "application/xml", "application/javascript", "application/yaml", "application/problem+json",
         "application/vnd.oai.openapi", "application/x-ndjson", "text/event-stream")
HIDDEN = "[hidden]"
# Shorter values turn up in pictures and archives by accident, and blanking them there would destroy the file.
_SHORTEST_IN_BINARY = 8


def _ways(value: str) -> set[str]:
    """How a program may write a value down: as it is, inside JSON (with or without letters as codes) and in an address."""
    return {value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1], quote(value, safe=""), quote_plus(value)}


def clean_answer(headers: dict[str, str], content: bytes, hidden: list[str], *, text: bool = False) -> tuple[dict[str, str], bytes]:
    """The answer of a program without the stored credentials that it received, whatever its size and type.

    Inside a file that is not text the place keeps its length, so that the file can still be opened. A value that the program
    compressed, encrypted or wrote in another way (for example as base64) cannot be recognized. The docs say so.
    """
    ways = sorted({way for value in hidden for way in _ways(value)}, key=len, reverse=True)
    if not ways:
        return headers, content
    cleaned = {}
    for name, value in headers.items():
        for way in ways:
            value = value.replace(way, HIDDEN)
        cleaned[name] = value
    text = text or headers.get("content-type", "").lower().startswith(_TEXT)
    if not text:
        try:
            content.decode("utf-8")
            text = True
        except UnicodeDecodeError:
            pass
    for way in ways:
        known = way.encode()
        if text:
            content = content.replace(known, HIDDEN.encode())
        elif len(known) >= _SHORTEST_IN_BINARY:
            content = content.replace(known, b"*" * len(known))
    return cleaned, content


def _calls_folder() -> Path:
    folder = data_folder() / "calls"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _file(name: str) -> Path | None:
    """Only names that this module made; a stored value can never point outside the folder."""
    return data_folder() / "calls" / name if name and "/" not in name and "\\" not in name and name.startswith("apc_") else None


def _write(name: str, body: bytes) -> str:
    handle, temporary = tempfile.mkstemp(prefix=".new-", dir=_calls_folder())
    try:
        with os.fdopen(handle, "wb") as target:
            target.write(body)
        os.replace(temporary, _calls_folder() / name)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return name


def _drop_files(*rows: Any) -> None:
    for row in rows:
        for name in (row["body_path"], row["answer_path"]):
            if (path := _file(name)) is not None:
                path.unlink(missing_ok=True)


def _body(content: Any) -> bytes:
    """Collect a body that may come in parts, and stop as soon as it is too large."""
    if content is None:
        return b""
    if isinstance(content, str):
        content = content.encode("utf-8")
    if isinstance(content, (bytes, bytearray)):
        parts: Iterable[bytes] = (bytes(content),)
    else:
        parts = content
    result = bytearray()
    for part in parts:
        result += part
        if len(result) > MAX_CALL_BYTES:
            raise PlatformValidationError(f"At most {MAX_CALL_BYTES // 1_000_000} MB can be sent to an app at once.")
    return bytes(result)


def clean_headers(headers: dict[str, Any] | None) -> dict[str, str]:
    result = {}
    for name, value in (headers or {}).items():
        key, text = str(name).strip().lower(), str(value)
        if key in _OWN_HEADERS or not key:
            continue
        if len(key) > 200 or len(text) > 8000 or any(not 32 <= ord(letter) <= 126 for letter in key + text):
            raise PlatformValidationError(f"The header {key[:60]} is not valid.")
        result[key] = text
    if len(result) > 32:
        raise PlatformValidationError("At most 32 headers can be sent to an app.")
    return result


class AppCalls:
    def __init__(self, store: PlatformStore | None = None) -> None:
        self.store = store or PlatformStore()

    # ---- the side that asks

    def http(self, *, tenant_id: str, project_id: str, app_id: str, method: str = "GET", path: str = "/", headers: dict[str, Any] | None = None,
             body: Any = None, timeout_seconds: float | None = None, max_bytes: int = MAX_CALL_BYTES, connected: bool = False) -> dict[str, Any]:
        """One request to the program itself. The answer has the shape of the ordinary outgoing HTTP service.

        ``connected``: it comes from the integration of the app, so only commands that still do what they did when the app
        was connected are possible.
        """
        verb = str(method).upper()
        if verb not in _METHODS:
            raise PlatformValidationError("This kind of request is not possible.")
        if not str(path).startswith("/") or any(ord(letter) < 33 or ord(letter) > 126 for letter in str(path)) or len(str(path)) > 8192:
            raise PlatformValidationError("The address inside the app starts with / and has no spaces.")
        if any(part in {".", ".."} for part in urlsplit(str(path)).path.split("/")):
            raise PlatformValidationError("The address inside the app must not contain . or ..")
        answer, content = self._ask(
            tenant_id=tenant_id, project_id=project_id, app_id=app_id, action="http", body=_body(body), timeout_seconds=timeout_seconds,
            connected=connected, method=verb, path=str(path), headers=clean_headers(headers))
        if len(content) > max_bytes:
            raise PlatformOperationError("The answer of the app is larger than this step may take.")
        kind = answer.headers.get("content-type", "")
        return {"status_code": answer.status, "content_type": kind, "headers": dict(answer.headers), "body": content}

    def logs(self, *, tenant_id: str, project_id: str, app_id: str, lines: int = 200) -> str:
        if type(lines) is not int or not 1 <= lines <= 2000:
            raise PlatformValidationError("Between 1 and 2000 lines can be shown.")
        _, content = self._ask(tenant_id=tenant_id, project_id=project_id, app_id=app_id, action="logs", lines=lines, timeout_seconds=15)
        return content.decode("utf-8", "replace")

    def _ask(self, *, tenant_id: str, project_id: str, app_id: str, action: str, body: bytes = b"", timeout_seconds: float | None = None,
             connected: bool = False, **fields: Any) -> tuple[AppAnswer, bytes]:
        require_enabled()
        longest = setting("LYNEWRIGHT_APP_CALL_TIMEOUT_SECONDS")
        seconds = max(1, min(longest, int(timeout_seconds or longest)))
        call_id, now = new_id("apc_"), time.time()
        body_name = ""
        with self.store.connection() as db:
            ensure_schema(db)
            app = app_row(db, app_id, tenant_id=tenant_id, project_id=project_id)
            version = version_row(db, app["id"], app["current_version"]) if app["current_version"] else None
            plan = plan_of(version) if version is not None else None
        if version is None or plan is None or not app["helper_id"]:
            raise PlatformConflictError(f"{app['name']} was not started yet.")
        if action == "http" and (version["state"] not in {"running", "unhealthy"} or app["desired"] != "running"):
            raise PlatformConflictError(f"{app['name']} is not running. Start it first.")
        if action == "http" and plan.kind == "background":
            raise PlatformConflictError(f"{app['name']} runs in the background and takes no requests.")
        hidden = known_secrets(self.store, plan)
        if action == "http" and plan.kind == "command":
            fields["commands"] = [item for item in commands_of(version) if item.enabled]
            if connected:
                allowed, hashes = load(app["connected_json"], {}).get("commands", {}), command_hashes(fields["commands"])
                fields["commands"] = [item for item in fields["commands"] if allowed.get(item.id) == hashes[item.id]]
                asked = re.fullmatch(r"/jobs/([^/]+)", urlsplit(fields["path"]).path)
                if fields["method"] == "POST" and asked and asked.group(1) not in {item.id for item in fields["commands"]}:
                    raise PlatformConflictError(f"This command of {app['name']} was changed or removed after the app was connected. "
                                                "Connect the app again, look at the command and approve it.")
        inline = len(body) <= INLINE_BYTES
        try:
            call = AppCall(call_id=call_id, app_id=app["id"], action=action, timeout_seconds=seconds, body_bytes=len(body),
                           body_base64=base64.b64encode(body).decode("ascii") if inline else "", **fields)
        except ValidationError as exc:
            raise PlatformValidationError("This request cannot be sent to the app.") from exc
        try:
            if not inline:
                body_name = _write(f"{call_id}.request", body)
            with self.store.connection() as db, db:
                db.execute("BEGIN IMMEDIATE")
                self._tidy(db)
                fresh = app_row(db, app_id, tenant_id=tenant_id, project_id=project_id)
                helper = db.execute("""SELECT h.*,w.name FROM app_helpers h JOIN deployment_workers w ON w.id=h.helper_id
                                       WHERE h.helper_id=? AND w.enabled=1""", (fresh["helper_id"],)).fetchone()
                if helper is None or is_silent(helper, now):
                    raise PlatformConflictError(f"The computer that runs {app['name']} does not answer. Check that it is switched on and connected.")
                for column, value, limit, message in (
                    ("app_id", app["id"], setting("LYNEWRIGHT_APP_CALLS_PER_APP"), f"{app['name']} is busy with other requests. Try again in a moment."),
                    ("helper_id", fresh["helper_id"], setting("LYNEWRIGHT_APP_CALLS_PER_HELPER"), "The computer that runs apps is busy. Try again in a moment."),
                ):
                    if db.execute(f"SELECT COUNT(*) FROM app_calls WHERE {column}=? AND state IN ('queued','taken')", (value,)).fetchone()[0] >= limit:
                        raise PlatformConflictError(message)
                pickup = setting("LYNEWRIGHT_APP_CALL_PICKUP_SECONDS")
                db.execute("""INSERT INTO app_calls(id,tenant_id,project_id,app_id,helper_id,state,call_json,body_path,created_at,expires_at)
                              VALUES(?,?,?,?,?,'queued',?,?,?,?)""",
                           (call_id, tenant_id, project_id, app["id"], fresh["helper_id"], call.model_dump_json(), body_name, now, now + pickup))
            signal_change(self.store)
            return self._wait(call_id, app, now + pickup, hidden)
        finally:
            self._forget(call_id, body_name)

    def _wait(self, call_id: str, app: Any, pickup_until: float, hidden: list[str]) -> tuple[AppAnswer, bytes]:
        fallback = get_settings().relay_result_fallback_poll_seconds
        # Woken by the commit that stores the answer; the fallback only bounds a missed wake-up.
        with change_listener(self.store) as changes:
            while True:
                mark = changes.mark()
                with self.store.connection() as db:
                    row = db.execute("SELECT * FROM app_calls WHERE id=?", (call_id,)).fetchone()
                now = time.time()
                if row is None or row["state"] == "expired":
                    raise PlatformOperationError(f"{app['name']} was stopped before it answered.")
                if row["state"] == "done":
                    return self._answer(row, app, hidden)
                until = pickup_until if row["state"] == "queued" else float(row["expires_at"])
                if now >= until:
                    # A request that was taken in this very moment is not lost: only a queued one can be withdrawn here.
                    with self.store.connection() as db, db:
                        ended = db.execute("UPDATE app_calls SET state='expired' WHERE id=? AND state=?", (call_id, row["state"])).rowcount
                    if not ended:
                        continue
                    if row["state"] == "queued":
                        raise PlatformOperationError(f"The computer that runs {app['name']} did not take the request in time. Nothing was done; you can try again.")
                    raise PlatformOperationError(
                        f"{app['name']} did not answer in time. It may still have done the work, so the request is not repeated by itself.")
                changes.wait(mark, min(fallback, max(0.0, until - now)))

    def _answer(self, row: Any, app: Any, hidden: list[str]) -> tuple[AppAnswer, bytes]:
        answer = AppAnswer.model_validate_json(row["answer_json"])
        path = _file(row["answer_path"])
        content = path.read_bytes() if path is not None else base64.b64decode(answer.body_base64)
        headers, content = clean_answer(answer.headers, content, hidden, text=bool(answer.error_code))
        answer = answer.model_copy(update={"headers": headers})
        if load(row["call_json"], {}).get("action") == "logs" or answer.error_code:
            content = redact(content.decode("utf-8", "replace"), hidden).encode()
        if answer.error_code:
            detail = clean_text("".join(letter if letter.isprintable() else " " for letter in content.decode("utf-8", "replace")[:300]),
                                label="The answer", largest=300)
            raise PlatformOperationError(f"{app['name']} could not be reached ({answer.error_code.replace('_', ' ')}).{f' {detail}' if detail else ''}")
        return answer, content

    def _forget(self, call_id: str, body_name: str) -> None:
        with self.store.connection() as db, db:
            row = db.execute("DELETE FROM app_calls WHERE id=? RETURNING body_path,answer_path", (call_id,)).fetchone()
        if row is not None:
            _drop_files(row)
        elif (path := _file(body_name)) is not None:
            path.unlink(missing_ok=True)

    @staticmethod
    def _tidy(db: sqlite3.Connection) -> None:
        """What a stopped server process left behind. The files of an unfinished upload go with it."""
        old = db.execute("DELETE FROM app_calls WHERE expires_at<? RETURNING body_path,answer_path", (time.time() - 60,)).fetchall()
        _drop_files(*old)
        folder = data_folder() / "calls"
        if old and folder.is_dir():
            for path in folder.iterdir():
                if path.stat().st_mtime < time.time() - 3600:
                    path.unlink(missing_ok=True)

    # ---- the side that answers

    def claim(self, identity: dict[str, str]) -> dict[str, Any] | None:
        now = time.time()
        with self.store.connection() as db:
            ensure_schema(db)
            if db.execute("SELECT 1 FROM app_calls WHERE helper_id=? AND state='queued' AND expires_at>=? LIMIT 1", (identity["id"], now)).fetchone() is None:
                return None
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("""SELECT * FROM app_calls WHERE helper_id=? AND tenant_id=? AND state='queued' AND expires_at>=?
                                    ORDER BY created_at,rowid LIMIT 1""", (identity["id"], identity["tenant_id"], now)).fetchone()
                if row is None:
                    return None
                call, lease = json.loads(row["call_json"]), secrets.token_hex(24)
                # A little longer than the helper itself waits for the program, so its own message arrives.
                kept = {"action": call["action"]}
                db.execute("UPDATE app_calls SET state='taken',lease_id=?,call_json=?,taken_at=?,expires_at=? WHERE id=?",
                           (lease, dump(kept), now, now + call["timeout_seconds"] + 10, row["id"]))
        return {"call": call, "lease_id": lease}

    def _taken(self, db: sqlite3.Connection, identity: dict[str, str], call_id: str, lease_id: str) -> Any:
        row = db.execute("SELECT * FROM app_calls WHERE id=? AND helper_id=? AND state='taken'", (call_id, identity["id"])).fetchone()
        if row is None or row["expires_at"] < time.time() or not hmac.compare_digest(str(row["lease_id"] or ""), str(lease_id or "")):
            raise PlatformConflictError("Nobody waits for this answer any more.")
        return row

    def body(self, identity: dict[str, str], call_id: str, lease_id: str) -> Path:
        with self.store.connection() as db:
            ensure_schema(db)
            path = _file(self._taken(db, identity, call_id, lease_id)["body_path"])
        if path is None or not path.is_file():
            raise PlatformNotFoundError("This request has no separate body.")
        return path

    def check_lease(self, identity: dict[str, str], call_id: str, lease_id: str) -> None:
        with self.store.connection() as db:
            ensure_schema(db)
            self._taken(db, identity, call_id, lease_id)

    def answer_body(self, identity: dict[str, str], call_id: str, lease_id: str, body: bytes) -> dict[str, Any]:
        if len(body) > MAX_CALL_BYTES:
            raise PlatformValidationError(f"An answer can have at most {MAX_CALL_BYTES // 1_000_000} MB.")
        self.check_lease(identity, call_id, lease_id)
        name = _write(f"{call_id}.answer", body)
        with self.store.connection() as db, db:
            if db.execute("UPDATE app_calls SET answer_path=? WHERE id=? AND state='taken' AND lease_id=?", (name, call_id, lease_id)).rowcount != 1:
                (_calls_folder() / name).unlink(missing_ok=True)
                raise PlatformConflictError("Nobody waits for this answer any more.")
        return {"recorded": True, "bytes": len(body)}

    def answer(self, identity: dict[str, str], call_id: str, lease_id: str, answer: AppAnswer) -> dict[str, bool]:
        try:
            inline = base64.b64decode(answer.body_base64, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise PlatformValidationError("The body of the answer is not valid.") from exc
        with self.store.connection() as db:
            ensure_schema(db)
            row = self._taken(db, identity, call_id, lease_id)
            version = db.execute("SELECT v.plan_json FROM app_versions v JOIN apps a ON a.current_version=v.id WHERE a.id=?", (row["app_id"],)).fetchone()
        path = _file(row["answer_path"])
        size = path.stat().st_size if path is not None and path.is_file() else len(inline)
        if answer.call_id != call_id or answer.body_bytes != size or (path is not None and inline):
            raise PlatformValidationError("The answer does not match its request.")
        # A secret that the program sends back does not reach the database either, not even for a moment.
        headers, inline = clean_answer({str(name).lower(): value for name, value in answer.headers.items()}, inline,
                                       known_secrets(self.store, plan_of(version)) if version is not None else [])
        stored = answer.model_copy(update={"body_base64": base64.b64encode(inline).decode("ascii"), "body_bytes": len(inline) if path is None else size,
                                           "headers": headers})
        with self.store.connection() as db, db:
            if db.execute("UPDATE app_calls SET state='done',answer_json=? WHERE id=? AND state='taken' AND lease_id=?",
                          (stored.model_dump_json(), call_id, lease_id)).rowcount != 1:
                raise PlatformConflictError("Nobody waits for this answer any more.")
        signal_change(self.store)
        return {"recorded": True}


# ---- the endpoint lynewright-app://<app_id> of a connection


def app_id_of(endpoint_url: Any) -> str:
    """The app that an address names, or empty for any other address."""
    match = re.match(ENDPOINT + r"(?=[/?]|$)", str(endpoint_url or ""))
    return match.group(1) if match else ""


def connection_request(store: PlatformStore, *, tenant_id: str, project_id: str | None, integration_id: str, connection_id: str | None, url: str,
                       method: str, headers: dict[str, str] | None = None, params: dict[str, Any] | None = None, json_body: Any = None,
                       content: Any = None, max_bytes: int = MAX_CALL_BYTES) -> dict[str, Any]:
    """An integration calls its own app. Another integration or another project never reaches it.

    How long it may take is a setting of apps, not of the integration: the program is on an own computer.
    """
    app_id = app_id_of(url)
    with store.connection() as db:
        ensure_schema(db)
        row = db.execute(
            """SELECT c.project_id,c.endpoint_url FROM platform_integration_connections c JOIN apps a ON a.id=? AND a.tenant_id=c.tenant_id
                 AND a.project_id=c.project_id AND a.removed_at IS NULL
               WHERE c.tenant_id=? AND c.integration_id=? AND (c.endpoint_url=? OR substr(c.endpoint_url,1,?)=?) AND c.enabled=1
                 AND (?='' OR c.id=?) LIMIT 1""",
            (app_id, tenant_id, integration_id, f"lynewright-app://{app_id}", len(f"lynewright-app://{app_id}/"), f"lynewright-app://{app_id}/", str(connection_id or ""), str(connection_id or ""))).fetchone()
    if row is None or app_id_of(row["endpoint_url"]) != app_id or (project_id and str(project_id) != str(row["project_id"])):
        raise PlatformNotFoundError("This connection does not belong to an app of this project.")
    rest = str(url).removeprefix(f"lynewright-app://{app_id}")
    path, _, query = rest.partition("?")
    if params:
        query = "&".join(part for part in (query, urlencode(params, doseq=True)) if part)
    path = quote(path or "/", safe="/%:@!$&'()*+,;=-._~")
    sent = dict(headers or {})
    if json_body is not None:
        content = json.dumps(json_body, ensure_ascii=False).encode("utf-8")
        if not any(name.lower() == "content-type" for name in sent):
            sent["Content-Type"] = "application/json"
    return AppCalls(store).http(
        tenant_id=tenant_id, project_id=str(row["project_id"]), app_id=app_id, method=method, path=path + (f"?{query}" if query else ""),
        headers=sent, body=content, max_bytes=max(max_bytes, 1), connected=True)
