"""A website with a front page and more pages. The owner changes texts and pictures in the browser."""
from __future__ import annotations

import re
from typing import Any

from kit import (App, H, Html, Problem, Request, Response, SETTINGS as S, T, database, field, go, one, recall, remember, remove_picture,
                 rich, rows, safe_url, save_picture)


def menu() -> list[tuple[str, str]]:
    return [(f"/{row['slug']}", row["title"]) for row in rows("SELECT slug,title FROM parts WHERE own_page=1 ORDER BY place,id")]


def nav(request: Request) -> list[tuple[str, str]]:
    return menu() + ([("/owner", T("edit"))] if request.owner else [])


app = App(nav=nav, schema="""
    CREATE TABLE IF NOT EXISTS parts(
        id INTEGER PRIMARY KEY, place INTEGER NOT NULL DEFAULT 0, slug TEXT NOT NULL UNIQUE, title TEXT NOT NULL,
        text TEXT NOT NULL DEFAULT '', style TEXT NOT NULL DEFAULT 'text', own_page INTEGER NOT NULL DEFAULT 0, picture TEXT NOT NULL DEFAULT '');
""")
FRONT = ("title", "intro", "button_text", "button_link", "address", "hours", "phone", "email")


def slug(title: str, but: int = 0) -> str:
    base = re.sub(r"[^\w]+", "-", title.casefold()).strip("-_")[:50] or "page"
    base = base if base not in {"owner", "sign-in", "sign-out", "health", "files", "api"} else f"{base}-1"
    name, count = base, 1
    while one("SELECT 1 FROM parts WHERE slug=? AND id<>?", name, but):
        count += 1
        name = f"{base}-{count}"
    return name


def first_texts() -> None:
    """The first start takes the texts from the settings. After that the owner's changes count."""
    if recall("filled"):
        return
    for index, part in enumerate(S.get("parts") or []):
        with database() as db:
            db.execute("INSERT INTO parts(place,slug,title,text,style,own_page) VALUES(?,?,?,?,?,?)", (
                index, slug(part["title"]), part["title"], part.get("text") or "", "boxes" if part.get("style") == "boxes" else "text",
                int(bool(part.get("own_page")))))
    remember("front", {key: S.get(key) or "" for key in FRONT})
    remember("filled", True)


first_texts()


def boxes(text: str) -> Html:
    """Every paragraph becomes a card. Its first line is the heading."""
    cards = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
        head, _line, rest = block.strip().partition("\n")
        if head:
            cards.append(H('<div class="card tight"><h3>{}</h3><div class="text soft">{}</div></div>', head.removeprefix("# "), rich(rest)))
    return H('<div class="grid">{}</div>', cards)


def picture(part: Any, cls: str = "photo") -> Html:
    return H('<img class="{}" src="/files/{}" alt="{}" loading="lazy">', cls, part["picture"], part["title"]) if part["picture"] else Html("")


def section(part: Any) -> Html:
    title, text = part["title"], part["text"]
    if part["own_page"]:
        short = re.split(r"\n\s*\n", text.strip())[0].replace("# ", "")[:220]
        return H('<a class="card link-card" href="/{}">{}<h2>{}</h2><p class="soft">{}</p><span class="more">{}</span></a>',
                 part["slug"], picture(part), title, short, T("read_more"))
    if part["style"] == "boxes":
        return H('<section class="part"><h2>{}</h2>{}{}</section>', title, picture(part), boxes(text))
    return H('<section class="part{}">{}<div class="text"><h2>{}</h2>{}</div></section>',
             " with-picture" if part["picture"] else "", picture(part), title, rich(text))


@app.get("/")
def front(request: Request) -> Response:
    info = recall("front", {})
    parts = rows("SELECT * FROM parts ORDER BY place,id")
    contact = [H("<div><dt>{}</dt><dd>{}</dd></div>", T(key), value) for key, value in (
        ("address", info.get("address")), ("hours", info.get("hours")),
        ("phone", H('<a href="tel:{}" dir="ltr">{}</a>', re.sub(r"[^\d+]", "", info["phone"]), info["phone"]) if info.get("phone") else ""),
        ("email", H('<a href="mailto:{}">{}</a>', info["email"], info["email"]) if info.get("email") else "")) if value]
    button = H('<p><a class="button" href="{}">{}</a></p>', safe_url(info.get("button_link")) if info.get("button_link") else "#contact",
               info["button_text"]) if info.get("button_text") else ""
    blocks: list[Html] = []
    links: list[Html] = []
    for part in parts:
        if part["own_page"]:
            links.append(section(part))
            continue
        if links:
            blocks.append(H('<div class="grid big-grid">{}</div>', links))
            links = []
        blocks.append(section(part))
    if links:
        blocks.append(H('<div class="grid big-grid">{}</div>', links))
    body = H('<div class="hero"><h1>{}</h1><div class="lead text">{}</div>{}</div>{}{}', info.get("title") or S["name"], rich(info.get("intro")), button, blocks,
             H('<section class="card contact" id="contact"><h2>{}</h2><dl>{}</dl></section>', T("contact"), contact) if contact else "")
    return app.page(request, S["name"], body, wide=True, plain_title=True)


# ---------------------------------------------------------------- only for the owner

@app.get("/owner", owner=True)
def edit(request: Request) -> Response:
    info = recall("front", {})
    parts = rows("SELECT * FROM parts ORDER BY place,id")
    items = [H('<li class="item"><span><strong>{}</strong><br><span class="soft">{}</span></span><span class="row">{}{}'
               '<a class="button quiet little" href="/owner/part/{}">{}</a></span></li>', part["title"],
               T("own_page") if part["own_page"] else T("on_front"),
               app.form(request, f"/owner/part/{part['id']}/up", H('<button class="button quiet little" aria-label="{}">&#8593;</button>', T("move_up", name=part["title"])), cls="inline") if index else "",
               app.form(request, f"/owner/part/{part['id']}/down", H('<button class="button quiet little" aria-label="{}">&#8595;</button>', T("move_down", name=part["title"])), cls="inline") if index + 1 < len(parts) else "",
               part["id"], T("edit")) for index, part in enumerate(parts)]
    body = H('<section class="card"><h2>{}</h2>{}</section><section class="card"><div class="row between"><h2>{}</h2><a class="button" href="/owner/part/new">{}</a></div>'
             '<ul class="list">{}</ul></section><p class="end"><a class="soft" href="/owner/password">{}</a></p>',
             T("front_page"), app.form(request, "/owner", [
                 field("title", T("big_title"), info.get("title"), required=True), field("intro", T("intro"), info.get("intro"), kind="textarea", rows=3),
                 H('<div class="two">{}{}</div>', field("button_text", T("button_text"), info.get("button_text")),
                   field("button_link", T("button_link"), info.get("button_link"), help=T("button_link_help"))),
                 field("address", T("address"), info.get("address")), field("hours", T("hours"), info.get("hours")),
                 H('<div class="two">{}{}</div>', field("phone", T("phone"), info.get("phone"), kind="tel"),
                   field("email", T("email"), info.get("email"), kind="email"))], button=T("save")),
             T("parts"), T("add"), items, T("password_change"))
    return app.page(request, T("edit_site"), body)


@app.post("/owner", owner=True)
def save_front(request: Request) -> Response:
    if not request.text("title"):
        raise Problem(T("needed", label=T("big_title")))
    remember("front", {key: request.text(key, 4000 if key == "intro" else 200) for key in FRONT})
    return go("/owner", "saved")


def part_or_problem(number: str) -> Any:
    part = one("SELECT * FROM parts WHERE id=?", int(number)) if number.isascii() and number.isdigit() else None
    if part is None:
        raise Problem(T("not_found"), 404)
    return part


@app.get("/owner/part/<number>", owner=True)
def part_page(request: Request, number: str) -> Response:
    part = {"id": "new", "title": "", "text": "", "style": "text", "own_page": 0, "picture": ""} if number == "new" else part_or_problem(number)
    fields = [field("title", T("title"), part["title"], required=True),
              field("text", T("text"), part["text"], kind="textarea", rows=12, limit=40_000, help=T("text_help")),
              field("style", T("look"), part["style"], kind="radio", required=True, options=[(key, T(f"style_{key}")) for key in ("text", "boxes")]),
              field("own_page", T("own_page"), part["own_page"], kind="checkbox"),
              picture(part, "photo small"), field("picture", T("picture"), kind="file", help=T("picture_help"), attributes=' accept="image/png,image/jpeg,image/webp,image/gif"')]
    if part["picture"]:
        fields.append(field("no_picture", T("remove_picture"), kind="checkbox"))
    body = H('<p><a href="/owner">{}</a></p><section class="card">{}</section>{}', T("back"),
             app.form(request, f"/owner/part/{part['id']}", fields, button=T("save"), upload=True),
             H('<div class="end">{}</div>', app.form(request, f"/owner/part/{part['id']}/delete", "", button=T("delete"), button_cls="danger little", ask=T("ask_delete"))) if number != "new" else "")
    return app.page(request, part["title"] or T("add"), body)


@app.post("/owner/part/<number>", owner=True)
def save_part(request: Request, number: str) -> Response:
    part = None if number == "new" else part_or_problem(number)
    title, text = request.text("title", 120), request.text("text", 40_000)
    if not title:
        raise Problem(T("needed", label=T("title")))
    old = part["picture"] if part else ""
    new = save_picture(request.files["picture"]) if request.files.get("picture") else ("" if request.form.get("no_picture") else old)
    values = (title, text, "boxes" if request.form.get("style") == "boxes" else "text", int(bool(request.form.get("own_page"))), new)
    if part is None and one("SELECT COUNT(*) AS n FROM parts")["n"] >= 200:
        raise Problem(T("storage_full"))
    name = slug(title, part["id"] if part else 0)
    with database() as db:
        if part is None:
            db.execute("INSERT INTO parts(title,text,style,own_page,picture,slug,place) VALUES(?,?,?,?,?,?,(SELECT COALESCE(MAX(place),0)+1 FROM parts))", (*values, name))
        else:
            db.execute("UPDATE parts SET title=?,text=?,style=?,own_page=?,picture=?,slug=? WHERE id=?", (*values, name, part["id"]))
    if old and old != new:
        remove_picture(old)
    return go("/owner", "saved")


@app.post("/owner/part/<number>/<action>", owner=True)
def move_or_delete(request: Request, number: str, action: str) -> Response:
    part = part_or_problem(number)
    with database() as db:
        order = [row["id"] for row in db.execute("SELECT id FROM parts ORDER BY place,id")]
        here = order.index(part["id"])
        if action == "delete":
            db.execute("DELETE FROM parts WHERE id=?", (part["id"],))
        elif action in {"up", "down"}:
            there = max(0, min(len(order) - 1, here + (-1 if action == "up" else 1)))
            order[here], order[there] = order[there], order[here]
            db.executemany("UPDATE parts SET place=? WHERE id=?", list(enumerate(order)))
        else:
            raise Problem(T("not_found"), 404)
    if action == "delete":
        remove_picture(part["picture"])
    return go("/owner", "deleted" if action == "delete" else "saved")


@app.get("/<name>")
def own_page(request: Request, name: str) -> Response:
    part = one("SELECT * FROM parts WHERE slug=? AND own_page=1", name)
    if part is None:
        raise Problem(T("not_found"), 404)
    content = boxes(part["text"]) if part["style"] == "boxes" else H('<div class="text">{}</div>', rich(part["text"]))
    return app.page(request, part["title"], H("{}{}", picture(part), content), wide=part["style"] == "boxes")


if __name__ == "__main__":
    app.run()
