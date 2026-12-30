"""A small web API that keeps records, with its own description (OpenAPI) and a page that explains it."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from datetime import date
from typing import Any

from kit import App, H, Html, Limiter, Problem, Request, Response, SETTINGS as S, T, as_json, database, go, now, one, recall, remember, rich, rows, utc

THINGS: list[dict[str, Any]] = S["things"]
BY_NAME = {item["name"]: item for item in THINGS}
KEY_FOR = S.get("key_for") or "all"  # "all": reading and writing need the key; "write": only writing; "none": no key
MOST, MOST_BYTES = 100_000, 200_000
TYPES = {"text": {"type": "string", "maxLength": 10_000}, "number": {"type": "number"}, "yes_no": {"type": "boolean"}, "date": {"type": "string", "format": "date"}}
wrong_keys = Limiter(30, 300)


def nav(request: Request) -> list[tuple[str, str]]:
    return [("/", T("guide")), ("/owner", T("key")), ("/owner/password", T("password"))] if request.owner else []


app = App(nav=nav, schema="""
    CREATE TABLE IF NOT EXISTS records(id INTEGER PRIMARY KEY, thing TEXT NOT NULL, data TEXT NOT NULL, words TEXT NOT NULL, created INTEGER NOT NULL, changed INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS records_thing ON records(thing,id);
""")


def allow(request: Request) -> None:
    """Check the key of the caller, when this request needs one."""
    if KEY_FOR == "none" or (KEY_FOR == "write" and request.method in {"GET", "HEAD"}):
        return
    given = request.headers.get("X-API-Key") or re.sub(r"^Bearer ", "", request.headers.get("Authorization") or "")
    wanted = recall("api_key") or ""
    if wanted and given and hmac.compare_digest(hashlib.sha256(given.encode()).hexdigest(), wanted):
        return
    if wrong_keys.full(request.peer):
        raise Problem("Too many wrong keys. Wait a few minutes.", 429)
    if given:
        wrong_keys.add(request.peer)
    raise Problem("Send the right key in the header X-API-Key. The owner finds it on the page /owner.", 401)


def thing_of(name: str) -> dict[str, Any]:
    if name not in BY_NAME:
        raise Problem(f"There is no {name[:60]} here.", 404)
    return BY_NAME[name]


def checked(request: Request, thing: dict[str, Any], whole: bool) -> dict[str, Any]:
    """The JSON object that was sent, after every field was checked."""
    if len(request.body) > MOST_BYTES:
        raise Problem("The record is too large.", 413)
    try:
        value = json.loads(request.body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise Problem("Send one JSON object.") from None
    if not isinstance(value, dict):
        raise Problem("Send one JSON object.")
    fields = {item["name"]: item for item in thing["fields"]}
    if unknown := [name for name in value if name not in fields]:
        raise Problem(f"Unknown field: {str(unknown[0])[:60]}. Known: {', '.join(fields)}.")
    for name, item in fields.items():
        if name not in value:
            if whole and item.get("required"):
                raise Problem(f"The field {name} is missing.")
            continue
        found, kind = value[name], item.get("type") or "text"
        if found is None and not item.get("required"):
            continue
        try:
            fits = {"text": isinstance(found, str) and len(found) <= 10_000 and (bool(found.strip()) or not item.get("required")), "number": isinstance(found, (int, float)) and not isinstance(found, bool) and abs(found) < 1e300,
                    "yes_no": isinstance(found, bool), "date": isinstance(found, str) and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", found)) and bool(date.fromisoformat(found))}[kind]
        except ValueError:
            fits = False
        if not fits:
            raise Problem(f"The field {name} must be {'text' if kind == 'text' else 'a number' if kind == 'number' else 'true or false' if kind == 'yes_no' else 'a date such as 2030-01-31'}.")
    return value


def shown(row: Any) -> dict[str, Any]:
    return {"id": row["id"], **json.loads(row["data"]), "created_at": utc(row["created"]).replace(" ", "T") + "Z", "updated_at": utc(row["changed"]).replace(" ", "T") + "Z"}


def words_of(data: dict[str, Any]) -> str:
    return " ".join(str(value) for value in data.values() if isinstance(value, (str, int, float)))[:20_000].casefold()


def record(thing: dict[str, Any], number_text: str) -> Any:
    row = one("SELECT * FROM records WHERE id=? AND thing=?", int(number_text), thing["name"]) if number_text.isascii() and number_text.isdigit() and len(number_text) < 16 else None
    if row is None:
        raise Problem("There is no record with this id.", 404)
    return row


@app.route("GET", "/api/<name>", form=False)
def find(request: Request, name: str) -> Response:
    allow(request)
    thing, values = thing_of(name), []
    where = "thing=?"
    values.append(name)
    for word in request.query.get("search", "")[:200].casefold().split():
        where += " AND words LIKE ? ESCAPE '\\'"
        values.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
    sizes = {}
    for key, usual, most in (("limit", 50, 200), ("offset", 0, 1_000_000)):
        text = request.query.get(key, str(usual))
        if not text.isascii() or not text.isdigit() or len(text) > 9:
            raise Problem(f"{key} is a whole number.")
        sizes[key] = min(int(text), most)
    for item in thing["fields"]:
        if item["name"] in request.query:
            text, kind = request.query[item["name"]], item.get("type") or "text"
            try:
                wanted: Any = float(text) if kind == "number" else int({"true": True, "false": False}[text.casefold()]) if kind == "yes_no" else text
            except (KeyError, ValueError):
                raise Problem(f"The value for {item['name']} does not fit.") from None
            where += " AND json_extract(data, ?) = ?"
            values += [f'$."{item["name"]}"', wanted]
    total = one(f"SELECT COUNT(*) AS n FROM records WHERE {where}", *values)["n"]
    found = rows(f"SELECT * FROM records WHERE {where} ORDER BY id DESC LIMIT ? OFFSET ?", *values, max(1, sizes["limit"]), sizes["offset"])
    return as_json({"items": [shown(row) for row in found], "total": total})


@app.route("POST", "/api/<name>", form=False)
def create(request: Request, name: str) -> Response:
    allow(request)
    data = checked(request, thing_of(name), True)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT COUNT(*) FROM records").fetchone()[0] >= MOST:
            raise Problem("The storage is full.", 507)
        number = db.execute("INSERT INTO records(thing,data,words,created,changed) VALUES(?,?,?,?,?)", (name, json.dumps(data, ensure_ascii=False), words_of(data), now(), now())).lastrowid
    return as_json(shown(record(thing_of(name), str(number))), 201)


@app.route("GET", "/api/<name>/<number_text>", form=False)
def read(request: Request, name: str, number_text: str) -> Response:
    allow(request)
    return as_json(shown(record(thing_of(name), number_text)))


@app.route("PATCH", "/api/<name>/<number_text>", form=False)
def update(request: Request, name: str, number_text: str) -> Response:
    allow(request)
    thing = thing_of(name)
    changes = checked(request, thing, False)
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT data FROM records WHERE id=? AND thing=?", (record(thing, number_text)["id"], name)).fetchone()
        if row is None:
            raise Problem("There is no record with this id.", 404)
        data = {**json.loads(row["data"]), **changes}
        db.execute("UPDATE records SET data=?,words=?,changed=? WHERE id=?", (json.dumps(data, ensure_ascii=False), words_of(data), now(), int(number_text)))
    return as_json(shown(record(thing, number_text)))


@app.route("DELETE", "/api/<name>/<number_text>", form=False)
def delete(request: Request, name: str, number_text: str) -> Response:
    allow(request)
    row = record(thing_of(name), number_text)
    with database() as db:
        db.execute("DELETE FROM records WHERE id=?", (row["id"],))
    return as_json({"deleted": True, "id": row["id"]})


# ---------------------------------------------------------------- the description

def openapi() -> dict[str, Any]:
    """The same rules as above, as an OpenAPI document that other programs read."""
    paths: dict[str, Any] = {}
    schemas: dict[str, Any] = {"Error": {"type": "object", "properties": {"error": {"type": "string"}}, "required": ["error"]}}
    number_in_path = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}

    def answers(schema: dict[str, Any], good: str = "200") -> dict[str, Any]:
        wrong = {"description": "Refused, with the reason", "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Error"}}}}
        return {good: {"description": "Done", "content": {"application/json": {"schema": schema}}}, "400": wrong, **({"401": wrong} if KEY_FOR != "none" else {}), "404": wrong}

    for thing in THINGS:
        name = thing["name"]
        label = "".join(part.capitalize() for part in name.split("_"))
        about = thing.get("about") or name.replace("_", " ")
        fields = {item["name"]: {**TYPES[item.get("type") or "text"], **({"description": item["about"]} if item.get("about") else {})} for item in thing["fields"]}
        need = [item["name"] for item in thing["fields"] if item.get("required")]
        schemas[f"{label}Input"] = {"type": "object", "properties": fields, **({"required": need} if need else {}), "additionalProperties": False}
        schemas[f"{label}Changes"] = {"type": "object", "properties": fields, "additionalProperties": False}
        schemas[label] = {"type": "object", "properties": {"id": {"type": "integer"}, **fields, "created_at": {"type": "string", "format": "date-time"}, "updated_at": {"type": "string", "format": "date-time"}}, "required": ["id"]}
        full = {"$ref": f"#/components/schemas/{label}"}
        open_read = {"security": []} if KEY_FOR == "write" else {}

        def body(schema: str) -> dict[str, Any]:
            return {"required": True, "content": {"application/json": {"schema": {"$ref": f"#/components/schemas/{schema}"}}}}

        paths[f"/api/{name}"] = {
            "get": {"operationId": f"list_{name}", "summary": f"Find records: {about}", **open_read, "parameters": [
                {"name": "search", "in": "query", "schema": {"type": "string"}, "description": "Words that must be in the record"},
                {"name": "limit", "in": "query", "schema": {"type": "integer", "minimum": 1, "maximum": 200, "default": 50}},
                {"name": "offset", "in": "query", "schema": {"type": "integer", "minimum": 0, "default": 0}},
                *[{"name": key, "in": "query", "schema": {k: v for k, v in value.items() if k in {"type", "format"}}} for key, value in fields.items() if key not in {"search", "limit", "offset"}]],
                "responses": answers({"type": "object", "properties": {"items": {"type": "array", "items": full}, "total": {"type": "integer"}}, "required": ["items", "total"]})},
            "post": {"operationId": f"create_{name}", "summary": f"Add a record: {about}", "requestBody": body(f"{label}Input"), "responses": answers(full, "201")}}
        paths[f"/api/{name}/{{id}}"] = {
            "parameters": [number_in_path],
            "get": {"operationId": f"get_{name}", "summary": f"Read one record: {about}", **open_read, "responses": answers(full)},
            "patch": {"operationId": f"update_{name}", "summary": f"Change fields of a record: {about}", "requestBody": body(f"{label}Changes"), "responses": answers(full)},
            "delete": {"operationId": f"delete_{name}", "summary": f"Delete a record: {about}", "responses": answers({"type": "object", "properties": {"deleted": {"type": "boolean"}, "id": {"type": "integer"}}})}}
    return {"openapi": "3.1.0", "info": {"title": S["title"], "version": "1.0.0", "description": str(S.get("intro") or "")}, "paths": paths,
            **({"security": [{"key": []}]} if KEY_FOR != "none" else {}),
            "components": {"schemas": schemas, **({"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-API-Key"}}} if KEY_FOR != "none" else {})}}


DOCUMENT = openapi()


@app.get("/openapi.json")
def document(request: Request) -> Response:
    return as_json(DOCUMENT)


def example(thing: dict[str, Any]) -> str:
    value = {item["name"]: {"text": item.get("example") or "Text", "number": 12.5, "yes_no": True, "date": "2030-01-31"}[item.get("type") or "text"] for item in thing["fields"]}
    return json.dumps(value, ensure_ascii=False, indent=2)


@app.get("/")
def guide(request: Request) -> Response:
    cards = []
    for thing in THINGS:
        name = thing["name"]
        lines = [H('<tr><td><span class="verb {}">{}</span></td><td><code dir="ltr">{}</code></td><td>{}</td></tr>', verb.lower(), verb, path, T(text)) for verb, path, text in (
            ("GET", f"/api/{name}", "api_list"), ("POST", f"/api/{name}", "api_add"), ("GET", f"/api/{name}/{{id}}", "api_read"),
            ("PATCH", f"/api/{name}/{{id}}", "api_change"), ("DELETE", f"/api/{name}/{{id}}", "api_delete"))]
        fields = [H('<tr><td><code dir="ltr">{}</code></td><td>{}{}</td><td class="soft">{}</td></tr>', item["name"], T("type_" + (item.get("type") or "text")),
                    H(' <span class="tag">{}</span>', T("required")) if item.get("required") else "", item.get("about") or "") for item in thing["fields"]]
        count = one("SELECT COUNT(*) AS n FROM records WHERE thing=?", name)["n"]
        cards.append(H('<section class="card" id="{0}"><div class="row between"><h2>{0}</h2><span class="tag">{1}</span></div>{2}<div class="scroll"><table class="stack"><tbody>{3}</tbody></table></div>'
                       '<h3>{4}</h3><div class="scroll"><table><tbody>{5}</tbody></table></div><h3>{6}</h3><pre dir="ltr"><code>{7}</code></pre></section>', name, T("records_count", count=count),
                       H('<p class="soft">{}</p>', thing["about"]) if thing.get("about") else "", lines, T("fields"), fields, T("example"), example(thing)))
    key = H('<p class="note warn">{}</p>', T("key_all" if KEY_FOR == "all" else "key_write")) if KEY_FOR != "none" else ""
    body = H('<div class="hero"><h1>{}</h1>{}<p class="row"><a class="button" href="/openapi.json">{}</a></p></div>{}{}', S["title"],
             H('<div class="lead text">{}</div>', rich(S["intro"])) if S.get("intro") else "", T("open_document"), key, cards)
    return app.page(request, S["title"], body, wide=True, plain_title=True)


# ---------------------------------------------------------------- only for the owner

@app.get("/owner", owner=True)
def key_page(request: Request, fresh: str = "") -> Response:
    show = H('<p class="note good">{}</p><pre dir="ltr"><code>{}</code></pre>', T("key_once"), fresh) if fresh else ""
    body = H('<section class="card"><p>{}</p>{}{}</section>', T("key_text") if KEY_FOR != "none" else T("no_key_needed"), show,
             app.form(request, "/owner/key", "", button=T("key_new"), ask=T("key_ask") if recall("api_key") else "") if KEY_FOR != "none" else Html(""))
    return app.page(request, T("key"), body)


@app.post("/owner/key", owner=True)
def new_key(request: Request) -> Response:
    if KEY_FOR == "none":
        return go("/owner")
    key = "key_" + secrets.token_urlsafe(32)
    remember("api_key", hashlib.sha256(key.encode()).hexdigest())
    return key_page(request, key)


if __name__ == "__main__":
    app.run()
