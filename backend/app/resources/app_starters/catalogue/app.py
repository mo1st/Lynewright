"""A catalogue with pictures, prices and a search, and a button to order or ask."""
from __future__ import annotations

import re
import secrets
from typing import Any

from kit import (App, H, Html, Problem, Request, Response, SETTINGS as S, T, csv_file, database, empty, field, go, kept, now, number, one,
                 pages, recall, remember, remove_picture, rich, rows, save_picture, show_number, utc, when)

STATES = ["new", "agreed", "finished", "refused"]
ORDERS = S.get("orders", True)
DECIMALS = 2 if S.get("decimals", True) else 0


def nav(request: Request) -> list[tuple[str, str]]:
    if not request.owner:
        return []
    return [("/", T("catalogue")), *([("/owner", T("orders"))] if ORDERS else []), ("/owner/items", T("items"))]


app = App(nav=nav, schema="""
    CREATE TABLE IF NOT EXISTS items(
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, text TEXT NOT NULL DEFAULT '', price REAL, kind TEXT NOT NULL DEFAULT '',
        picture TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'shown', words TEXT NOT NULL DEFAULT '', changed INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS orders(
        id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, item INTEGER, item_name TEXT NOT NULL, price REAL, amount INTEGER NOT NULL,
        name TEXT NOT NULL, contact TEXT NOT NULL, message TEXT NOT NULL DEFAULT '', state TEXT NOT NULL DEFAULT 'new', created INTEGER NOT NULL);
""")


def put_item(db: Any, values: dict[str, Any], item: int | None = None) -> None:
    words = f"{values['name']} {values['kind']} {values['text']}".casefold()
    line = (values["name"], values["text"], values["price"], values["kind"], values["picture"], values["state"], words, now())
    if item is None:
        db.execute("INSERT INTO items(name,text,price,kind,picture,state,words,changed) VALUES(?,?,?,?,?,?,?,?)", line)
    else:
        db.execute("UPDATE items SET name=?,text=?,price=?,kind=?,picture=?,state=?,words=?,changed=? WHERE id=?", (*line, item))


if not recall("filled"):
    with database() as first:
        for entry in S.get("items") or []:
            put_item(first, {"name": entry["name"], "text": entry.get("text") or "", "price": number(entry.get("price")),
                             "kind": entry.get("kind") or "", "picture": "", "state": "shown"})
    remember("filled", True)


def money(value: Any) -> str:
    if value is None:
        return T("price_on_request")
    text, sign = show_number(value, DECIMALS), str(S.get("currency") or "")
    return f"{sign}{text}" if sign in {"$", "£", "€", "¥", "₹"} and "," not in show_number(1.5, 1) else f"{text} {sign}".strip()


def picture(item: Any, big: bool = False) -> Html:
    if item["picture"]:
        return H('<img class="cover{}" src="/files/{}" alt="{}" loading="lazy">', " big-cover" if big else "", item["picture"], item["name"])
    # Without a picture: a quiet pattern that is always the same for one item.
    shift = sum(ord(sign) for sign in item["name"]) % 6
    return H('<div class="cover blank blank-{}{}" aria-hidden="true"><span>{}</span></div>', shift, " big-cover" if big else "", item["name"][:1].upper())


@app.get("/")
def catalogue(request: Request) -> Response:
    kinds = [row["kind"] for row in rows("SELECT DISTINCT kind FROM items WHERE state<>'hidden' AND kind<>'' ORDER BY kind COLLATE NOCASE")]
    kind, words, order = request.query.get("kind", ""), request.query.get("q", "")[:100], request.query.get("sort", "")
    where, values = "state<>'hidden'", []
    if kind in kinds:
        where, values = where + " AND kind=?", [kind]
    for word in words.casefold().split():
        where += " AND words LIKE ? ESCAPE '\\'"
        values.append("%" + re.sub(r"([\\%_])", r"\\\1", word) + "%")
    by = {"cheap": "price IS NULL,price", "dear": "price IS NULL,price DESC", "name": "name COLLATE NOCASE"}.get(order, "id")
    count = one(f"SELECT COUNT(*) AS n FROM items WHERE {where}", *values)["n"]
    offset, links = pages(request, count, 24)
    found = rows(f"SELECT * FROM items WHERE {where} ORDER BY {by} LIMIT 24 OFFSET ?", *values, offset)
    cards = [H('<a class="card product{}" href="/item/{}">{}<div class="product-text"><h2>{}</h2>{}<p class="price">{}</p></div></a>',
               " sold" if item["state"] == "sold" else "", item["id"], picture(item), item["name"],
               H('<p class="soft">{}</p>', item["kind"]) if item["kind"] else "", T("sold_out") if item["state"] == "sold" else money(item["price"])) for item in found]
    filters = H('<form class="filter" role="search"><input type="search" name="q" value="{words}" placeholder="{search}" aria-label="{search}">{kinds}{sort}<button class="button quiet">{search}</button></form>',
                words=words, search=T("search"), kinds=H('<select name="kind" aria-label="{}" data-send>{}</select>', T("kind"), [
                    H('<option value="{}"{}>{}</option>', key, Html(" selected") if key == kind else "", text) for key, text in [("", T("all")), *[(item, item) for item in kinds]]]) if kinds else "",
                sort=H('<select name="sort" aria-label="{}" data-send>{}</select>', T("sort"), [
                    H('<option value="{}"{}>{}</option>', key, Html(" selected") if key == order else "", T(text)) for key, text in (
                        ("", "sort_first"), ("cheap", "sort_cheap"), ("dear", "sort_dear"), ("name", "sort_name"))]))
    body = H('<div class="hero"><h1>{}</h1>{}</div>{}{}{}', S["title"], H('<div class="lead text">{}</div>', rich(S["intro"])) if S.get("intro") else "",
             filters if count or words or kind else "",
             H('<div class="grid products">{}</div>', cards) if cards else empty(T("nothing_found"), T("other_words")) if words or kind else empty(T("nothing_yet"), T("no_items")), links)
    return app.page(request, S["title"], body, wide=True, plain_title=True)


def item_or_problem(number_text: str, hidden: bool = False) -> Any:
    item = one("SELECT * FROM items WHERE id=?", int(number_text)) if number_text.isascii() and number_text.isdigit() else None
    if item is None or (item["state"] == "hidden" and not hidden):
        raise Problem(T("not_found"), 404)
    return item


def item_page(request: Request, item: Any, problem: str = "", status: int = 200) -> Response:
    values = request.form
    form = ""
    if item["state"] == "sold":
        form = H('<p class="note warn">{}</p>', T("sold_out"))
    elif ORDERS:
        form = H('<section class="card" id="order"><h2>{}</h2>{}{}</section>', S.get("button") or T("order"),
                 H('<p class="note bad" role="alert">{}</p>', problem) if problem else "",
                 app.form(request, f"/item/{item['id']}", [
                     field("amount", T("amount"), values.get("amount", "1"), kind="number", required=True, attributes=' min="1" max="999" inputmode="numeric"'),
                     field("name", T("your_name"), values.get("name", ""), required=True, attributes=' autocomplete="name"'),
                     field("contact", T("your_contact"), values.get("contact", ""), required=True, help=T("contact_help")),
                     field("message", T("message"), values.get("message", ""), kind="textarea", rows=3)], button=S.get("button") or T("order")))
    body = H('<p><a href="/">{}</a></p><div class="split"><div>{}</div><div class="text"><h1>{}</h1>{}<p class="big">{}</p>{}</div></div>{}{}',
             T("back"), picture(item, True), item["name"], H('<p><span class="tag">{}</span></p>', item["kind"]) if item["kind"] else "", money(item["price"]),
             rich(item["text"]), form, H('<p class="end"><a class="button quiet little" href="/owner/item/{}">{}</a></p>', item["id"], T("edit")) if request.owner else "")
    return app.page(request, item["name"], body, plain_title=True, status=status)


@app.get("/item/<number_text>")
def show_item(request: Request, number_text: str) -> Response:
    return item_page(request, item_or_problem(number_text))


@app.post("/item/<number_text>")
def order_item(request: Request, number_text: str) -> Response:
    item = item_or_problem(number_text)
    if not ORDERS or item["state"] != "shown":
        raise Problem(T("sold_out"), 409)
    try:
        amount, name, contact = request.text("amount", 3), request.text("name"), request.text("contact")
        if not re.fullmatch(r"[1-9]\d{0,2}", amount) or not amount.isascii():
            raise Problem(T("wrong_value", label=T("amount")))
        for value, label in ((name, T("your_name")), (contact, T("your_contact"))):
            if not value:
                raise Problem(T("needed", label=label))
        message, code = request.text("message", 4000), secrets.token_urlsafe(18)
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] >= 50_000:
                raise Problem(T("storage_full"), 503)
            db.execute("INSERT INTO orders(code,item,item_name,price,amount,name,contact,message,created) VALUES(?,?,?,?,?,?,?,?,?)",
                       (code, item["id"], item["name"], item["price"], int(amount), name, contact, message, now()))
    except Problem as problem:
        return item_page(request, item, problem.text, problem.status)
    return go(f"/sent/{code}")


def order_details(order: Any) -> Html:
    total = [H("<dt>{}</dt><dd>{}</dd>", T("total"), money(order["price"] * order["amount"]))] if order["price"] is not None else []
    return H('<dl class="details"><dt>{}</dt><dd>{} &times; {}</dd>{}<dt>{}</dt><dd>{}</dd><dt>{}</dt><dd>{}</dd>{}</dl>', T("item"), order["amount"], order["item_name"],
             total, T("your_name") if not order["id"] else T("name"), order["name"], T("contact"), order["contact"],
             H("<dt>{}</dt><dd>{}</dd>", T("message"), order["message"]) if order["message"] else "")


@app.get("/sent/<code>")
def sent(request: Request, code: str) -> Response:
    order = one("SELECT * FROM orders WHERE code=?", code)
    if order is None:
        raise Problem(T("not_found"), 404)
    body = H('<section class="card"><div class="tick" aria-hidden="true">&#10003;</div><div class="center"><h1>{}</h1></div><div class="center soft">{}</div>'
             '<p class="center"><span class="tag on">{}</span></p>{}<p class="soft center">{}</p></section><p class="center"><a class="button quiet" href="/">{}</a></p>',
             T("thank_you"), rich(S.get("thanks") or T("we_got_order")), T("order_" + order["state"]), order_details(order), T("keep_page"), T("catalogue"))
    return app.page(request, T("thank_you"), body, plain_title=True)


# ---------------------------------------------------------------- only for the owner

@app.get("/owner", owner=True)
def orders(request: Request) -> Response:
    if not ORDERS:
        return go("/owner/items")
    totals = {row["state"]: row["n"] for row in rows("SELECT state,COUNT(*) AS n FROM orders GROUP BY state")}
    here = request.query.get("state", "")
    here = here if here in STATES else ""
    if not totals:
        return app.page(request, T("orders"), empty(T("no_orders"), T("no_orders_text"), H('<p><a class="button" href="/owner/items">{}</a></p>', T("items"))), wide=True)
    offset, links = pages(request, totals.get(here, 0) if here else sum(totals.values()), 50)
    found = rows("SELECT * FROM orders WHERE ?='' OR state=? ORDER BY id DESC LIMIT 50 OFFSET ?", here, here, offset)
    tabs = [H('<a href="/owner{}"{}>{}<b>{}</b></a>', f"?state={state}" if state else "", H(' aria-current="true"') if state == here else "",
              T("order_" + state) if state else T("all"), totals.get(state, 0) if state else sum(totals.values())) for state in ("", *STATES)]
    items = [H('<li><a class="item" href="/owner/order/{}"><span><strong>{} &times; {}</strong><br><span class="soft">{} · {}</span></span><span class="tag{}">{}</span><span class="soft">{}</span></a></li>',
               order["id"], order["amount"], order["item_name"], order["name"], order["contact"], " on" if order["state"] == "new" else "", T("order_" + order["state"]), when(order["created"])) for order in found]
    body = H('<div class="row between"><div class="tabs">{}</div><a class="button quiet" href="/owner/orders.csv?{}">{}</a></div><ul class="list">{}</ul>{}', tabs, kept(request, "state"), T("export"), items, links)
    return app.page(request, T("orders"), body, wide=True)


@app.get("/owner/orders.csv", owner=True)
def export(request: Request) -> Response:
    state = request.query.get("state", "")
    found = rows("SELECT * FROM orders WHERE ?='' OR state=? ORDER BY id", state, state)
    return csv_file("orders", [T("number"), T("state"), T("item"), T("amount"), T("price"), T("name"), T("contact"), T("message"), T("received")],
                    [[row["id"], T("order_" + row["state"]), row["item_name"], row["amount"], row["price"], row["name"], row["contact"], row["message"], utc(row["created"])] for row in found])


def order_or_problem(number_text: str) -> Any:
    order = one("SELECT * FROM orders WHERE id=?", int(number_text)) if number_text.isascii() and number_text.isdigit() else None
    if order is None:
        raise Problem(T("not_found"), 404)
    return order


@app.get("/owner/order/<number_text>", owner=True)
def order_page(request: Request, number_text: str) -> Response:
    order = order_or_problem(number_text)
    body = H('<p><a href="/owner">{}</a></p><section class="card"><div class="row between"><h1>{}</h1><span class="soft">{}</span></div>{}</section><section class="card">{}</section><div class="end">{}</div>',
             T("back_to_list"), T("order_number", number=order["id"]), when(order["created"]), order_details(order),
             app.form(request, f"/owner/order/{order['id']}", field("state", T("state"), order["state"], kind="select", required=True, options=[(key, T("order_" + key)) for key in STATES]), button=T("save")),
             app.form(request, f"/owner/order/{order['id']}/delete", "", button=T("delete"), button_cls="danger little", ask=T("ask_delete")))
    return app.page(request, T("order_number", number=order["id"]), body, plain_title=True)


@app.post("/owner/order/<number_text>", owner=True)
def save_order(request: Request, number_text: str) -> Response:
    order, state = order_or_problem(number_text), request.text("state")
    if state not in STATES:
        raise Problem(T("wrong_value", label=T("state")))
    with database() as db:
        db.execute("UPDATE orders SET state=? WHERE id=?", (state, order["id"]))
    return go("/owner", "saved")


@app.post("/owner/order/<number_text>/delete", owner=True)
def delete_order(request: Request, number_text: str) -> Response:
    order = order_or_problem(number_text)
    with database() as db:
        db.execute("DELETE FROM orders WHERE id=?", (order["id"],))
    return go("/owner", "deleted")


@app.get("/owner/items", owner=True)
def items(request: Request) -> Response:
    found = rows("SELECT * FROM items ORDER BY id DESC LIMIT 2000")
    lines = [H('<li><a class="item" href="/owner/item/{}"><span class="row">{}<span><strong>{}</strong><br><span class="soft">{}</span></span></span>{}<span>{}</span></a></li>',
               item["id"], picture(item), item["name"], item["kind"], H('<span class="tag">{}</span>', T("item_" + item["state"])) if item["state"] != "shown" else "", money(item["price"])) for item in found]
    body = H('<div class="end"><a class="button" href="/owner/item/new">{}</a></div>{}<p class="end"><a class="soft" href="/owner/password">{}</a></p>', T("add"),
             H('<ul class="list thumbs">{}</ul>', lines) if lines else empty(T("nothing_yet"), T("add_first")), T("password_change"))
    return app.page(request, T("items"), body)


NEW = {"id": "new", "name": "", "text": "", "price": None, "kind": "", "picture": "", "state": "shown"}


def item_form(request: Request, item: Any, problem: str = "", status: int = 200) -> Response:
    price = "" if item["price"] is None else show_number(item["price"], DECIMALS)
    values = {key: request.form.get(key, item[key] if key != "price" else price) for key in ("name", "text", "price", "kind", "state")}
    fields = [field("name", T("name"), values["name"], required=True),
              H('<div class="two">{}{}</div>', field("price", T("price"), values["price"], help=T("price_help"), attributes=' inputmode="decimal"'), field("kind", T("kind"), values["kind"], help=T("kind_help"))),
              field("text", T("text"), values["text"], kind="textarea", rows=6), picture(item) if item["picture"] else "",
              field("picture", T("picture"), kind="file", help=T("picture_help"), attributes=' accept="image/png,image/jpeg,image/webp,image/gif"'),
              field("no_picture", T("remove_picture"), kind="checkbox") if item["picture"] else "",
              field("state", T("state"), values["state"], kind="select", required=True, options=[(key, T("item_" + key)) for key in ("shown", "sold", "hidden")])]
    body = H('<p><a href="/owner/items">{}</a></p><section class="card">{}{}</section>{}', T("back_to_list"), H('<p class="note bad" role="alert">{}</p>', problem) if problem else "",
             app.form(request, f"/owner/item/{item['id']}", fields, button=T("save"), upload=True),
             H('<div class="end">{}</div>', app.form(request, f"/owner/item/{item['id']}/delete", "", button=T("delete"), button_cls="danger little", ask=T("ask_delete"))) if item["id"] != "new" else "")
    return app.page(request, item["name"] or T("add"), body, status=status)


@app.get("/owner/item/<number_text>", owner=True)
def edit_item(request: Request, number_text: str) -> Response:
    return item_form(request, NEW if number_text == "new" else item_or_problem(number_text, True))


@app.post("/owner/item/<number_text>", owner=True)
def save_item(request: Request, number_text: str) -> Response:
    item = NEW if number_text == "new" else item_or_problem(number_text, True)
    try:
        name, price = request.text("name", 120), request.text("price", 30)
        if not name:
            raise Problem(T("needed", label=T("name")))
        if price and (number(price) is None or number(price) < 0):  # type: ignore[operator]
            raise Problem(T("wrong_value", label=T("price")))
        if item is NEW and one("SELECT COUNT(*) AS n FROM items")["n"] >= 2000:
            raise Problem(T("storage_full"))
        state, text, kind = request.text("state"), request.text("text", 4000), request.text("kind", 60)
        new = save_picture(request.files["picture"]) if request.files.get("picture") else ("" if request.form.get("no_picture") else item["picture"])
    except Problem as problem:
        return item_form(request, item, problem.text, problem.status)
    with database() as db:
        put_item(db, {"name": name, "text": text, "price": number(price), "kind": kind, "picture": new,
                      "state": state if state in {"shown", "sold", "hidden"} else "shown"}, None if item is NEW else item["id"])
    if item["picture"] and item["picture"] != new:
        remove_picture(item["picture"])
    return go("/owner/items", "saved")


@app.post("/owner/item/<number_text>/delete", owner=True)
def delete_item(request: Request, number_text: str) -> Response:
    item = item_or_problem(number_text, True)
    with database() as db:
        db.execute("DELETE FROM items WHERE id=?", (item["id"],))
    remove_picture(item["picture"])
    return go("/owner/items", "deleted")


if __name__ == "__main__":
    app.run()
