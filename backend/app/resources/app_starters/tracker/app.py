"""Own records with numbers over time: what is there now, how it changed, and a picture of it."""
from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Any

from kit import App, H, Html, Problem, Request, Response, SETTINGS as S, T, csv_file, database, empty, field, go, kept, number, one, pages, recall, remember, rows, show_number

# How the numbers of one thing belong together.
WAYS = {"latest": "way_latest", "add": "way_add", "sum": "way_sum"}
PERIODS = {"30": 30, "90": 90, "365": 365}


def nav(request: Request) -> list[tuple[str, str]]:
    return [("/", T("overview")), ("/records", T("records")), ("/things", S["things_word"]), ("/owner/password", T("password"))] if request.owner else []


app = App(nav=nav, schema="""
    CREATE TABLE IF NOT EXISTS things(
        id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, unit TEXT NOT NULL DEFAULT '', way TEXT NOT NULL, low REAL, goal REAL);
    CREATE TABLE IF NOT EXISTS records(
        id INTEGER PRIMARY KEY, thing INTEGER NOT NULL REFERENCES things(id) ON DELETE CASCADE, day TEXT NOT NULL, amount REAL NOT NULL, note TEXT NOT NULL DEFAULT '');
    CREATE INDEX IF NOT EXISTS records_day ON records(thing,day,id);
""")

if not recall("filled"):
    with database() as first:
        for entry in S.get("things") or []:
            first.execute("INSERT OR IGNORE INTO things(name,unit,way,low,goal) VALUES(?,?,?,?,?)", (
                entry["name"], entry.get("unit") or "", S["way"], number(entry.get("low")), number(entry.get("goal"))))
    remember("filled", True)


def amount(value: float | None, unit: str = "") -> str:
    return f"{show_number(value)} {unit}".strip() if value is not None else "–"


def points(thing: Any, days: int) -> tuple[list[tuple[date, float]], float | None]:
    """The values to draw, one for each day, and the number that matters now."""
    today, start = date.today() + timedelta(days=1), date.today() - timedelta(days=days - 1)
    if thing["way"] == "latest":
        found = rows("SELECT day,amount FROM records WHERE id IN (SELECT MAX(r.id) FROM records r WHERE r.thing=? GROUP BY r.day) ORDER BY day", thing["id"])
        line = [(date.fromisoformat(row["day"]), row["amount"]) for row in found]
        return [item for item in line if start <= item[0] <= today], line[-1][1] if line else None
    found = [(date.fromisoformat(row["day"]), row["total"]) for row in rows("SELECT day,SUM(amount) AS total FROM records WHERE thing=? GROUP BY day ORDER BY day", thing["id"])]
    if thing["way"] == "add":
        total, line = 0.0, []
        for day, change in found:
            total = round(total + change, 9)
            line.append((day, total))
        return [item for item in line if start <= item[0] <= today], total if line else None
    step = 1 if days <= 31 else 7 if days <= 100 else 31
    bars: dict[date, float] = {}
    for index in range(0, days, step):
        bars[start + timedelta(days=index)] = 0.0
    for day, change in found:
        if start <= day <= today:
            key = start + timedelta(days=min((day - start).days, days - 1) // step * step)
            bars[key] = round(bars[key] + change, 9)
    return list(bars.items()), round(sum(bars.values()), 9) if found else None


def nice(high: float) -> float:
    """A round number just above the highest value, for the scale."""
    if high <= 0:
        return 1.0
    size = 10.0 ** len(str(int(high))) / 10 if high >= 1 else 10.0 ** -next(index for index in range(1, 12) if high * 10 ** index >= 1)
    return next(size * step for step in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10) if size * step >= high * 0.9999)


def chart(thing: Any, line: list[tuple[date, float]], days: int) -> Html:
    """A line for a level, bars for sums. Every value has a tip, and the records page is the same as a table."""
    wide, high, left, top, foot = 460, 200, 50, 16, 26
    goal = thing["goal"] is not None and thing["way"] != "sum"  # The bars are days or weeks; a goal for the whole time does not fit there.
    if not line or (thing["way"] == "sum" and not any(value for _day, value in line)):
        return H('<p class="soft center no-chart">{}</p>', T("no_numbers_here"))
    values = [value for _day, value in line] + ([thing["goal"]] if goal else [])
    most, least = nice(max(max(values), 0)), min(0.0, *values)
    if thing["way"] == "latest" and min(values) > 0 and min(values) > max(values) * 0.6:
        space = (max(values) - min(values)) * 0.25 or max(values) * 0.05
        most, least = max(values) + space, min(values) - space
    elif least < 0:
        least = -nice(-least)
        most = nice(max(values)) if max(values) > 0 else 0.0
    start = date.today() - timedelta(days=days - 1)
    down = lambda value: top + (high - top - foot) * (1 - (value - least) / ((most - least) or 1))  # noqa: E731
    across = lambda day: left + (wide - left - 14) * min(1, max(0, (day - start).days / max(1, days - 1)))  # noqa: E731
    parts = []
    for step in range(3):
        value = least + (most - least) * step / 2
        parts.append(H('<line class="grid-line" x1="{}" x2="{}" y1="{y}" y2="{y}"/><text x="{}" y="{t}" text-anchor="end">{}</text>',
                       left, wide - 6, left - 8, show_number(value, None if abs(value) < 1 or value == int(value) else 1), y=f"{down(value):.1f}", t=f"{down(value) + 4:.1f}"))
    if thing["way"] == "sum":
        space = (wide - left - 14) / len(line)
        thick = max(2.0, min(22.0, space - 2))
        for index, (day, value) in enumerate(line):
            x, y, base = left + space * (index + 0.5) - thick / 2, down(max(value, 0)), down(min(value, 0))
            round_top = min(4.0, thick / 2, max(0.0, base - y))
            shape = f"M{x:.1f} {base:.1f}V{y + round_top:.1f}Q{x:.1f} {y:.1f} {x + round_top:.1f} {y:.1f}H{x + thick - round_top:.1f}Q{x + thick:.1f} {y:.1f} {x + thick:.1f} {y + round_top:.1f}V{base:.1f}Z"
            parts.append(H('<g class="hit"><rect x="{}" y="{}" width="{}" height="{}"/><path class="column-shape" d="{}"/><title>{}: {}</title></g>', f"{left + space * index:.1f}", top, f"{space:.1f}",
                           high - top - foot, shape if value else "", day.isoformat(), amount(value, thing["unit"])))
    else:
        dots = [(across(day), down(value), day, value) for day, value in line]
        path = f"M{dots[0][0]:.1f} {dots[0][1]:.1f}"
        for x, y, _day, _value in dots[1:]:
            path += (f"H{x:.1f}V{y:.1f}" if thing["way"] == "add" else f"L{x:.1f} {y:.1f}")
        parts.append(H('<path class="area" d="{}"/><path class="line" d="{}"/>', f"{path}V{high - foot}H{dots[0][0]:.1f}Z", path))
        few = len(dots) <= 40
        for index, (x, y, day, value) in enumerate(dots):
            parts.append(H('<g class="hit"><circle class="wide-dot" cx="{x}" cy="{y}" r="14"/><circle class="dot{small}" cx="{x}" cy="{y}" r="4"/><title>{day}: {value}</title></g>',
                           x=f"{x:.1f}", y=f"{y:.1f}", small="" if few or index == len(dots) - 1 else " quiet-dot", day=day.isoformat(), value=amount(value, thing["unit"])))
    if goal and least <= thing["goal"] <= most:
        parts.append(H('<line class="goal" x1="{}" x2="{}" y1="{y}" y2="{y}"/><text x="{}" y="{t}" text-anchor="end">{}</text>', left, wide - 6, wide - 8, T("goal"),
                       y=f"{down(thing['goal']):.1f}", t=f"{down(thing['goal']) - 6:.1f}"))
    for place, day in ((left, start), (wide - 6, date.today())):
        parts.append(H('<text x="{}" y="{}" text-anchor="{}">{}</text>', place, high - 6, "start" if place == left else "end", f"{day.day:02d}.{day.month:02d}."))
    return H('<svg class="chart" viewBox="0 0 {} {}" role="img" aria-label="{}" direction="ltr">{}</svg>', wide, high,
             T("chart_of", name=thing["name"], days=days), parts)


def things() -> list[Any]:
    return rows("SELECT * FROM things ORDER BY id")


def record_form(request: Request, known: list[Any], problem: str = "") -> Html:
    values = request.form
    options = [(thing["id"], thing["name"]) for thing in known]
    chosen = values.get("thing") or request.query.get("thing") or (known[0]["id"] if len(known) == 1 else "")
    way = {thing["way"] for thing in known}
    return H('<section class="card" id="add"><h2>{}</h2>{}{}</section>', T("new_record"), H('<p class="note bad" role="alert">{}</p>', problem) if problem else "",
             app.form(request, "/records", H('<div class="two">{}{}{}{}</div>',
                 field("thing", S["thing_word"], chosen, kind="select", required=True, options=options),
                 field("amount", T("value"), values.get("amount", ""), required=True, help=T("minus_help") if way == {"add"} else "", attributes=' inputmode="text"' if "add" in way else ' inputmode="decimal"'),
                 field("day", T("day"), values.get("day") or date.today().isoformat(), kind="date", required=True, attributes=' data-today="value"' + (' data-kept="1"' if values.get("day") else "")),
                 field("note", T("note"), values.get("note", ""))), button=T("add")))


def reached(thing: Any, value: float | None) -> bool:
    """A goal can also be below the first number, for example a weight."""
    if thing["goal"] is None or value is None or thing["way"] == "sum":
        return False
    first = one("SELECT amount FROM records WHERE thing=? ORDER BY day,id LIMIT 1", thing["id"])
    down = thing["way"] == "latest" and first is not None and first["amount"] > thing["goal"]
    return value <= thing["goal"] if down else value >= thing["goal"]


def overview(request: Request, problem: str = "", status: int = 200) -> Response:
    if not request.owner:
        return go("/sign-in?next=/owner")
    known = things()
    if not known:
        return app.page(request, S["title"], empty(T("nothing_yet"), T("first_thing"), H('<p><a class="button" href="/things">{}</a></p>', T("add"))), wide=True)
    days = PERIODS.get(request.query.get("days", ""), 90)
    cards = []
    for thing in known:
        line, value = points(thing, days)
        note: Any = ""
        if thing["low"] is not None and value is not None and value <= thing["low"]:
            note = H('<span class="tag warn-tag">{}</span>', T("is_low"))
        elif reached(thing, value):
            note = H('<span class="tag good-tag">{}</span>', T("goal_reached"))
        cards.append(H('<section class="card thing"><div class="row between"><h2>{}</h2>{}</div><div><p class="big">{}</p><p class="soft">{}</p></div>{}'
                       '<p class="end"><a href="/records?thing={}">{}</a></p></section>', thing["name"], note, amount(value, thing["unit"]),
                       [T("sum_of_days", days=days) if thing["way"] == "sum" else T("right_now"), f" · {T('goal')}: {amount(thing['goal'], thing['unit'])}" if thing["goal"] is not None else ""], chart(thing, line, days), thing["id"], T("records")))
    periods = [H('<a href="/?days={}"{}>{}</a>', key, H(' aria-current="true"') if value == days else "", T("days_" + key)) for key, value in PERIODS.items()]
    body = H('{}<div class="tabs">{}</div><div class="grid charts">{}</div>', record_form(request, known, problem), periods, cards)
    return app.page(request, S["title"], body, wide=True, status=status)


@app.get("/")
def front(request: Request) -> Response:
    return overview(request)


@app.get("/owner", owner=True)
def owner(request: Request) -> Response:
    return go("/", request.query.get("done", ""))


@app.post("/records", owner=True)
def add_record(request: Request) -> Response:
    try:
        thing, value, day = request.text("thing", 12), number(request.text("amount", 40)), request.text("day", 10)
        found = one("SELECT * FROM things WHERE id=?", int(thing)) if thing.isascii() and thing.isdigit() else None
        if found is None:
            raise Problem(T("needed", label=S["thing_word"]))
        if value is None:
            raise Problem(T("wrong_value", label=T("value")))
        try:
            real = re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) and date.fromisoformat(day)
        except ValueError:
            real = None
        if not real or not date(1970, 1, 1) <= real <= date.today() + timedelta(days=1):
            raise Problem(T("wrong_value", label=T("day")))
        if one("SELECT COUNT(*) AS n FROM records")["n"] >= 200_000:
            raise Problem(T("storage_full"))
        with database() as db:
            db.execute("INSERT INTO records(thing,day,amount,note) VALUES(?,?,?,?)", (found["id"], day, value, request.text("note", 500)))
    except Problem as problem:
        return overview(request, problem.text, problem.status)
    return go("/", "saved")


def chosen(request: Request) -> tuple[str, list[Any]]:
    thing = request.query.get("thing", "")
    return ("WHERE r.thing=?", [int(thing)]) if thing.isascii() and thing.isdigit() and len(thing) < 12 else ("", [])


@app.get("/records", owner=True)
def records(request: Request) -> Response:
    where, values = chosen(request)
    count = one(f"SELECT COUNT(*) AS n FROM records r {where}", *values)["n"]
    offset, links = pages(request, count, 100)
    found = rows(f"SELECT r.*,t.name,t.unit FROM records r JOIN things t ON t.id=r.thing {where} ORDER BY r.day DESC,r.id DESC LIMIT 100 OFFSET ?", *values, offset)
    lines = [H('<tr><td>{}</td><td>{}</td><td class="figure">{}</td><td class="soft">{}</td><td class="end">{}</td></tr>', row["day"], row["name"], amount(row["amount"], row["unit"]), row["note"],
               app.form(request, f"/records/{row['id']}/delete", H('<button class="link" aria-label="{}">&#10005;</button>', T("delete")), cls="inline", ask=T("ask_delete"))) for row in found]
    pick = H('<form class="filter"><select name="thing" aria-label="{}" data-send>{}</select><button class="button quiet">{}</button></form>', S["thing_word"], [
        H('<option value="{}"{}>{}</option>', key, Html(" selected") if str(key) == request.query.get("thing", "") else "", text) for key, text in [("", T("all")), *[(thing["id"], thing["name"]) for thing in things()]]], T("show"))
    body = H('<div class="row between">{}<a class="button quiet" href="/records.csv?{}">{}</a></div>{}{}', pick, kept(request, "thing"), T("export"),
             H('<section class="card"><div class="scroll"><table><thead><tr><th>{}</th><th>{}</th><th class="figure">{}</th><th>{}</th><th></th></tr></thead><tbody>{}</tbody></table></div></section>',
               T("day"), S["thing_word"], T("value"), T("note"), lines) if lines else empty(T("nothing_yet"), T("no_records")), links)
    return app.page(request, T("records"), body, wide=True)


@app.get("/records.csv", owner=True)
def export(request: Request) -> Response:
    where, values = chosen(request)
    found = rows(f"SELECT r.*,t.name,t.unit FROM records r JOIN things t ON t.id=r.thing {where} ORDER BY r.day,r.id", *values)
    return csv_file("records", [T("day"), S["thing_word"], T("value"), T("unit"), T("note")], [[row["day"], row["name"], row["amount"], row["unit"], row["note"]] for row in found])


@app.post("/records/<number_text>/delete", owner=True)
def delete_record(request: Request, number_text: str) -> Response:
    if number_text.isascii() and number_text.isdigit():
        with database() as db:
            db.execute("DELETE FROM records WHERE id=?", (int(number_text),))
    return go("/records", "deleted")


def thing_form(request: Request, thing: Any, problem: str = "") -> Html:
    values = {key: request.form.get(key, thing[key]) if key in {"name", "unit", "way"} else request.form.get(key, "" if thing[key] is None else show_number(thing[key]))
              for key in ("name", "unit", "way", "low", "goal")}
    return H("{}{}", H('<p class="note bad" role="alert">{}</p>', problem) if problem else "", app.form(request, f"/things/{thing['id']}", [
        H('<div class="two">{}{}</div>', field("name", T("name"), values["name"], required=True, limit=80), field("unit", T("unit"), values["unit"], help=T("unit_help"), limit=20)),
        field("way", T("way"), values["way"], kind="radio", required=True, options=[(key, T(text)) for key, text in WAYS.items()]),
        H('<div class="two">{}{}</div>', field("low", T("low"), values["low"], help=T("low_help")), field("goal", T("goal"), values["goal"]))], button=T("save")))


def new_thing() -> dict[str, Any]:
    return {"id": "new", "name": "", "unit": "", "way": S["way"], "low": None, "goal": None}


def things_page(request: Request, problem: str = "", status: int = 200) -> Response:
    items = [H('<li><a class="item" href="/things/{}"><span><strong>{}</strong><br><span class="soft">{}</span></span><span class="soft">{}</span></a></li>',
               thing["id"], thing["name"], T(WAYS[thing["way"]]), thing["unit"]) for thing in things()]
    body = H('{}<section class="card"><h2>{}</h2>{}</section>', H('<ul class="list">{}</ul>', items) if items else "", T("add"), thing_form(request, new_thing(), problem))
    return app.page(request, S["things_word"], body, status=status)


@app.get("/things", owner=True)
def show_things(request: Request) -> Response:
    return things_page(request)


def thing_or_problem(number_text: str) -> Any:
    thing = one("SELECT * FROM things WHERE id=?", int(number_text)) if number_text.isascii() and number_text.isdigit() else None
    if thing is None:
        raise Problem(T("not_found"), 404)
    return thing


def thing_page(request: Request, thing: Any, problem: str = "", status: int = 200) -> Response:
    return app.page(request, thing["name"], H('<p><a href="/things">{}</a></p><section class="card">{}</section><div class="end">{}</div>', T("back_to_list"), thing_form(request, thing, problem),
                    app.form(request, f"/things/{thing['id']}/delete", "", button=T("delete"), button_cls="danger little", ask=T("ask_delete_all"))), status=status)


@app.get("/things/<number_text>", owner=True)
def edit_thing(request: Request, number_text: str) -> Response:
    return thing_page(request, thing_or_problem(number_text))


@app.post("/things/<number_text>", owner=True)
def save_thing(request: Request, number_text: str) -> Response:
    thing = new_thing() if number_text == "new" else thing_or_problem(number_text)
    try:
        name, way = request.text("name", 80), request.text("way")
        if not name:
            raise Problem(T("needed", label=T("name")))
        if way not in WAYS:
            raise Problem(T("wrong_value", label=T("way")))
        limits = []
        for key in ("low", "goal"):
            text = request.text(key, 40)
            if text and number(text) is None:
                raise Problem(T("wrong_value", label=T(key)))
            limits.append(number(text))
        if one("SELECT 1 FROM things WHERE name=? AND id<>?", name, thing["id"] if thing["id"] != "new" else 0):
            raise Problem(T("name_taken"))
        if thing["id"] == "new" and one("SELECT COUNT(*) AS n FROM things")["n"] >= 100:
            raise Problem(T("storage_full"))
        line = (name, request.text("unit", 20), way, *limits)
    except Problem as problem:
        return things_page(request, problem.text, 400) if thing["id"] == "new" else thing_page(request, thing, problem.text, 400)
    with database() as db:
        if thing["id"] == "new":
            db.execute("INSERT INTO things(name,unit,way,low,goal) VALUES(?,?,?,?,?)", line)
        else:
            db.execute("UPDATE things SET name=?,unit=?,way=?,low=?,goal=? WHERE id=?", (*line, thing["id"]))
    return go("/things", "saved")


@app.post("/things/<number_text>/delete", owner=True)
def delete_thing(request: Request, number_text: str) -> Response:
    thing = thing_or_problem(number_text)
    with database() as db:
        db.execute("DELETE FROM things WHERE id=?", (thing["id"],))
    return go("/things", "deleted")


if __name__ == "__main__":
    app.run()
