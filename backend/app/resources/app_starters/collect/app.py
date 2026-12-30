"""A public form and a private list of everything that was sent."""
from __future__ import annotations

import json
import re
import secrets
from datetime import date
from typing import Any

from kit import (App, H, Html, Problem, Request, Response, SETTINGS as S, T, as_json, csv_file, database, empty, field, go, kept, now, number,
                 one, pages, rich, rows, show_number, utc, when)

FIELDS = S["fields"]
STATES = S["states"]
FREE = S.get("free_state")
PLACES = int(S.get("places") or 0)
MOST = 50_000
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DAY = next((item["label"] for item in FIELDS if item["type"] == "date"), "")
TIME = next((item["label"] for item in FIELDS if item["type"] == "time"), "")


def nav(request: Request) -> list[tuple[str, str]]:
    return [("/", T("the_form")), ("/owner", T("list")), ("/owner/password", T("password"))] if request.owner else []


app = App(nav=nav, schema="""
    CREATE TABLE IF NOT EXISTS entries(
        id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, state TEXT NOT NULL, data TEXT NOT NULL, words TEXT NOT NULL,
        day TEXT NOT NULL DEFAULT '', hour TEXT NOT NULL DEFAULT '', note TEXT NOT NULL DEFAULT '', created INTEGER NOT NULL);
    CREATE INDEX IF NOT EXISTS entries_time ON entries(day,hour);
    CREATE INDEX IF NOT EXISTS entries_state ON entries(state,id);
""")


def times() -> list[str]:
    """The times that can be chosen, or none when every time is allowed."""
    try:
        first, last = ([int(part) for part in str(S[key]).split(":")] for key in ("first_time", "last_time"))
        step = int(S.get("minutes") or 30)
    except (KeyError, ValueError):
        return []
    start, end = first[0] * 60 + first[1], last[0] * 60 + last[1]
    return [f"{minute // 60:02d}:{minute % 60:02d}" for minute in range(start, end + 1, max(5, step))] if end >= start else []


def closed(day: str) -> bool:
    try:
        return WEEKDAYS[date.fromisoformat(day).weekday()] in (S.get("closed_days") or [])
    except ValueError:
        return True


def full(day: str) -> list[str]:
    """The times of one day that have no place left."""
    if not PLACES:
        return []
    return [row["hour"] for row in rows("SELECT hour FROM entries WHERE day=? AND state<>? GROUP BY hour HAVING COUNT(*)>=?",
                                        day, FREE or "\x00", PLACES)]


def inputs(values: dict[str, str]) -> list[Html]:
    """The questions of the form."""
    result = []
    for index, item in enumerate(FIELDS):
        name, kind, label = f"f{index}", item["type"], item["label"]
        value, need = values.get(name, ""), bool(item.get("required"))
        choices, attributes = [part for part in item.get("choices") or [] if part], ""
        if kind == "yes_no":
            result.append(field(name, label, value, kind="checkbox", required=need))
        elif kind == "choice":
            result.append(field(name, label, value, kind="radio" if len(choices) <= 5 else "select", required=need, options=choices))
        elif kind == "time" and times():
            result.append(field(name, label, value, kind="select", required=need, options=times(),
                                attributes=H(' data-full="{}"', T("full"))))
        else:
            if kind == "date":
                attributes = ' data-today="min"'
                if TIME and times():
                    attributes += f' data-taken="/taken" data-times="f{[item["label"] for item in FIELDS].index(TIME)}"'
            complete = {"email": "email", "phone": "tel"}.get(kind)
            attributes += f' autocomplete="{complete}"' if complete else ""
            result.append(field(name, label, value, required=need, limit=4000 if kind == "long_text" else 200, attributes=attributes,
                                kind={"long_text": "textarea", "phone": "tel", "number": "text", "email": "email", "date": "date",
                                      "time": "time"}.get(kind, "text")))
    return result


def read(request: Request) -> dict[str, str]:
    """Check what was sent. A wrong answer names its question."""
    found: dict[str, str] = {}
    for index, item in enumerate(FIELDS):
        kind, label = item["type"], item["label"]
        value = request.text(f"f{index}", 4000 if kind == "long_text" else 200)
        if kind == "yes_no":
            value = T("yes") if value else (T("no") if not item.get("required") else "")
        if not value:
            if item.get("required"):
                raise Problem(T("needed", label=label))
            continue
        wrong = (
            (kind == "email" and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value))
            or (kind == "phone" and not (re.fullmatch(r"[\d\s()+./-]{5,40}", value) and sum(sign.isdigit() for sign in value) >= 5))
            or (kind == "choice" and value not in (item.get("choices") or []))
            or (kind == "number" and number(value) is None)
            or (kind == "date" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value))
            or (kind == "time" and (not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value) or bool(times()) and value not in times())))
        if wrong:
            raise Problem(T("wrong_value", label=label))
        if kind == "date" and closed(value):
            raise Problem(T("closed_day"))
        found[label] = show_number(number(value)) if kind == "number" else value
    if not found:
        raise Problem(T("empty_form"))
    return found


def form_page(request: Request, problem: str = "", status: int = 200) -> Response:
    body = H('{intro}<section class="card">{problem}{form}</section>{notice}',
             intro=H('<div class="lead text">{}</div>', rich(S["intro"])) if S.get("intro") else "",
             problem=H('<p class="note bad" role="alert">{}</p>', problem) if problem else "",
             form=app.form(request, "/", inputs(request.form), button=S.get("button") or T("send")),
             notice=H('<div class="soft text">{}</div>', rich(S["notice"])) if S.get("notice") else "")
    return app.page(request, S["title"], body, status=status)


@app.get("/")
def show_form(request: Request) -> Response:
    return form_page(request)


@app.get("/taken")
def taken(request: Request) -> Response:
    day = request.query.get("day", "")
    return as_json({"closed": closed(day), "taken": full(day)})


@app.post("/")
def send(request: Request) -> Response:
    try:
        found = read(request)
        day, hour = found.get(DAY, ""), found.get(TIME, "")
        code = secrets.token_urlsafe(18)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM entries").fetchone()[0] >= MOST:
                raise Problem(T("storage_full"), 503)
            if PLACES and DAY and TIME and day and hour and db.execute(
                    "SELECT COUNT(*) FROM entries WHERE day=? AND hour=? AND state<>?", (day, hour, FREE or "\x00")).fetchone()[0] >= PLACES:
                raise Problem(T("time_taken"), 409)
            db.execute("INSERT INTO entries(code,state,data,words,day,hour,created) VALUES(?,?,?,?,?,?,?)",
                       (code, STATES[0], json.dumps(found, ensure_ascii=False), " ".join(found.values()).casefold(), day, hour, now()))
    except Problem as problem:
        return form_page(request, problem.text, problem.status)
    return go(f"/sent/{code}")


def details(entry: Any) -> Html:
    return H('<dl class="details">{}</dl>', [H("<dt>{}</dt><dd>{}</dd>", label, value) for label, value in json.loads(entry["data"]).items()])


@app.get("/sent/<code>")
def sent(request: Request, code: str) -> Response:
    entry = one("SELECT * FROM entries WHERE code=?", code)
    if entry is None:
        raise Problem(T("not_found"), 404)
    body = H('<section class="card"><div class="tick" aria-hidden="true">&#10003;</div><div class="center"><h1>{}</h1></div>'
             '<div class="center soft">{}</div><p class="center"><span class="tag on">{}</span></p>{}'
             '<p class="soft center">{}</p></section><p class="center"><a class="button quiet" href="/">{}</a></p>',
             T("thank_you"), rich(S.get("thanks") or T("we_got_it")), entry["state"], details(entry), T("keep_page"), T("send_another"))
    return app.page(request, T("thank_you"), body, plain_title=True)


# ---------------------------------------------------------------- only for the owner

def chosen(request: Request) -> tuple[str, list[str]]:
    where, values = "1=1", []
    if request.query.get("state") in STATES:
        where, values = "state=?", [request.query["state"]]
    for word in request.query.get("q", "")[:100].casefold().split():
        where += " AND words LIKE ? ESCAPE '\\'"
        values.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
    return where, values


@app.get("/owner", owner=True)
def entries(request: Request) -> Response:
    where, values = chosen(request)
    count = one(f"SELECT COUNT(*) AS n FROM entries WHERE {where}", *values)["n"]
    offset, links = pages(request, count, 50)
    found = rows(f"SELECT * FROM entries WHERE {where} ORDER BY id DESC LIMIT 50 OFFSET ?", *values, offset)
    totals = {row["state"]: row["n"] for row in rows("SELECT state,COUNT(*) AS n FROM entries GROUP BY state")}
    here, words = request.query.get("state", ""), request.query.get("q", "")
    if not totals:
        return app.page(request, T("list"), empty(T("nothing_yet"), T("share_form"), H(
            '<p><button class="button" type="button" data-copy="/" data-done="{}">{}</button></p>', T("copied"), T("copy_link"))), wide=True)
    tabs = [H('<a href="/owner"{}>{}<b>{}</b></a>', H(' aria-current="true"') if not here else "", T("all"), sum(totals.values()))]
    tabs += [H('<a href="/owner?state={}"{}>{}<b>{}</b></a>', state, H(' aria-current="true"') if here == state else "", state, totals.get(state, 0))
             for state in STATES]
    items = []
    for entry in found:
        shown = list(json.loads(entry["data"]).values())
        items.append(H('<li><a class="item" href="/owner/entry/{}"><span><strong>{}</strong><br><span class="soft">{}</span></span>'
                       '<span class="tag{}">{}</span><span class="soft">{}</span></a></li>', entry["id"], shown[0][:90],
                       [H("{}<bdi>{}</bdi>", " · " if place else "", text.replace("\n", " ")[:60]) for place, text in enumerate(shown[1:4])], " on" if entry["state"] == STATES[0] else "",
                       entry["state"], when(entry["created"])))
    body = H('<div class="tabs">{tabs}</div><div class="row between"><form class="filter" action="/owner" role="search">'
             '<input type="search" name="q" value="{words}" placeholder="{search}" aria-label="{search}">{state}<button class="button quiet">{search}</button></form>'
             '<a class="button quiet" href="/owner/list.csv?{same}">{export}</a></div>{items}{links}',
             tabs=tabs, words=words, search=T("search"), state=H('<input type="hidden" name="state" value="{}">', here) if here else "",
             same=kept(request, "q", "state"), export=T("export"), items=H('<ul class="list">{}</ul>', items) if items else empty(T("nothing_found"), T("other_words")), links=links)
    return app.page(request, T("list"), body, wide=True)


@app.get("/owner/list.csv", owner=True)
def export(request: Request) -> Response:
    where, values = chosen(request)
    found = rows(f"SELECT * FROM entries WHERE {where} ORDER BY id", *values)
    data = [json.loads(entry["data"]) for entry in found]
    head = [item["label"] for item in FIELDS]
    head += sorted({label for item in data for label in item} - set(head))
    lines = [[entry["id"], entry["state"], *[item.get(label, "") for label in head], entry["note"], utc(entry["created"])]
             for entry, item in zip(found, data)]
    return csv_file("list", [T("number"), T("state"), *head, T("note"), T("received")], lines)


def entry_or_problem(number_text: str) -> Any:
    entry = one("SELECT * FROM entries WHERE id=?", int(number_text)) if number_text.isascii() and number_text.isdigit() else None
    if entry is None:
        raise Problem(T("not_found"), 404)
    return entry


@app.get("/owner/entry/<number_text>", owner=True)
def entry_page(request: Request, number_text: str) -> Response:
    entry = entry_or_problem(number_text)
    states = list(dict.fromkeys([*STATES, entry["state"]]))
    body = H('<p><a href="/owner">{back}</a></p><section class="card"><div class="row between"><h1>{title}</h1><span class="soft">{when}</span></div>{details}</section>'
             '<section class="card">{form}</section><div class="end">{delete}</div>',
             back=T("back_to_list"), title=T("entry", number=entry["id"]), when=when(entry["created"]), details=details(entry),
             form=app.form(request, f"/owner/entry/{entry['id']}", [
                 field("state", T("state"), entry["state"], kind="select", required=True, options=states),
                 field("note", T("own_note"), entry["note"], kind="textarea", rows=3, help=T("only_you"))], button=T("save")),
             delete=app.form(request, f"/owner/entry/{entry['id']}/delete", "", button=T("delete"), button_cls="danger little", ask=T("ask_delete")))
    return app.page(request, T("entry", number=entry["id"]), body, plain_title=True)


@app.post("/owner/entry/<number_text>", owner=True)
def save_entry(request: Request, number_text: str) -> Response:
    entry = entry_or_problem(number_text)
    state = request.text("state")
    if state not in STATES and state != entry["state"]:
        raise Problem(T("wrong_value", label=T("state")))
    with database() as db:
        db.execute("UPDATE entries SET state=?,note=? WHERE id=?", (state, request.text("note", 4000), entry["id"]))
    return go("/owner", "saved")


@app.post("/owner/entry/<number_text>/delete", owner=True)
def delete_entry(request: Request, number_text: str) -> Response:
    entry = entry_or_problem(number_text)
    with database() as db:
        db.execute("DELETE FROM entries WHERE id=?", (entry["id"],))
    return go("/owner", "deleted")


if __name__ == "__main__":
    app.run()
