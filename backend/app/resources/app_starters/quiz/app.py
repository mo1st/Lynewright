"""A quiz with points or a survey, and the results for the owner."""
from __future__ import annotations

import hashlib
import json
import secrets

from kit import App, H, Html, Problem, Request, Response, SETTINGS as S, T, csv_file, database, empty, field, go, now, one, pages, rich, rows, utc, when

QUIZ = S.get("kind") != "survey"
QUESTIONS = S["questions"]
# Answers belong to exactly these questions. When a question is changed, older answers are kept but not mixed in.
KEYS = [hashlib.sha256(json.dumps([item["question"], item.get("answers") or []], ensure_ascii=False).encode()).hexdigest()[:12] for item in QUESTIONS]
MARKED = [index for index, item in enumerate(QUESTIONS) if QUIZ and item.get("right")]


def nav(request: Request) -> list[tuple[str, str]]:
    return [("/", T("front_page")), ("/owner", T("results")), ("/owner/password", T("password"))] if request.owner else []


app = App(nav=nav, schema="""
    CREATE TABLE IF NOT EXISTS sheets(
        id INTEGER PRIMARY KEY, code TEXT NOT NULL UNIQUE, name TEXT NOT NULL DEFAULT '', points INTEGER NOT NULL, most INTEGER NOT NULL, created INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS answers(sheet INTEGER NOT NULL REFERENCES sheets(id) ON DELETE CASCADE, question TEXT NOT NULL, answer TEXT NOT NULL);
    CREATE INDEX IF NOT EXISTS answers_question ON answers(question,answer);
    CREATE INDEX IF NOT EXISTS answers_sheet ON answers(sheet);
""")


def sheet_page(request: Request, problem: str = "", status: int = 200) -> Response:
    values, cards = request.form, []
    for index, item in enumerate(QUESTIONS):
        need, name = item.get("required", True), f"q{index}"
        count = H('<p class="soft count">{}</p>', T("question_of", number=index + 1, last=len(QUESTIONS)))
        if item.get("answers"):
            options = [H('<label class="option"><input type="radio" name="{}" value="{}"{}{}><span>{}</span></label>', name, place,
                         Html(" checked") if values.get(name) == str(place) else "", Html(" required") if need else "", answer) for place, answer in enumerate(item["answers"])]
            cards.append(H('<fieldset class="card question">{}<legend>{}{}</legend><div class="options">{}</div></fieldset>', count, item["question"],
                           "" if need else H(' <em class="soft">{}</em>', T("optional")), options))
        else:
            cards.append(H('<div class="card question">{}{}</div>', count, field(name, item["question"], values.get(name, ""), kind="textarea", required=need, rows=3, limit=2000)))
    if S.get("ask_name"):
        cards.append(H('<div class="card">{}</div>', field("name", T("your_name"), values.get("name", ""), required=True, attributes=' autocomplete="name"')))
    body = H("{}{}{}", H('<div class="lead text">{}</div>', rich(S["intro"])) if S.get("intro") else "",
             H('<p class="note bad" role="alert">{}</p>', problem) if problem else "", app.form(request, "/", cards, button=S.get("button") or T("finish"), cls="form questions"))
    return app.page(request, S["title"], body, status=status)


@app.get("/")
def show(request: Request) -> Response:
    return sheet_page(request)


@app.post("/")
def finish(request: Request) -> Response:
    try:
        given: list[tuple[str, str]] = []
        points = 0
        for index, item in enumerate(QUESTIONS):
            value, options = request.text(f"q{index}", 2000), item.get("answers") or []
            if options and value:
                if not value.isascii() or not value.isdigit() or int(value) >= len(options):
                    raise Problem(T("wrong_value", label=item["question"]))
                value = options[int(value)]
                points += int(index in MARKED and value == item["right"])
            if not value:
                if item.get("required", True):
                    raise Problem(T("needed", label=item["question"]))
                continue
            given.append((KEYS[index], value))
        name, code = request.text("name", 80) if S.get("ask_name") else "", secrets.token_urlsafe(18)
        if S.get("ask_name") and not name:
            raise Problem(T("needed", label=T("your_name")))
        with database() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM sheets").fetchone()[0] >= 50_000:
                raise Problem(T("storage_full"), 503)
            sheet = db.execute("INSERT INTO sheets(code,name,points,most,created) VALUES(?,?,?,?,?)", (code, name, points, len(MARKED), now())).lastrowid
            db.executemany("INSERT INTO answers(sheet,question,answer) VALUES(?,?,?)", [(sheet, key, value) for key, value in given])
    except Problem as problem:
        return sheet_page(request, problem.text, problem.status)
    return go(f"/result/{code}")


def ring(points: int, most: int) -> Html:
    share = points / most if most else 0
    return H('<svg class="ring" viewBox="0 0 120 120" role="img" aria-label="{}"><circle cx="60" cy="60" r="52"/><circle class="part" cx="60" cy="60" r="52" stroke-dasharray="{} 400"/>'
             '<text x="60" y="68" text-anchor="middle">{}/{}</text></svg>', T("points_of", points=points, most=most), f"{share * 326.7:.1f}", points, most)


@app.get("/result/<code>")
def result(request: Request, code: str) -> Response:
    sheet = one("SELECT * FROM sheets WHERE code=?", code)
    if sheet is None:
        raise Problem(T("not_found"), 404)
    given = {row["question"]: row["answer"] for row in rows("SELECT question,answer FROM answers WHERE sheet=?", sheet["id"])}
    if not sheet["most"]:
        body = H('<section class="card"><div class="tick" aria-hidden="true">&#10003;</div><div class="center"><h1>{}</h1></div><div class="center soft">{}</div></section>', T("thank_you"), rich(S.get("thanks") or T("answers_saved")))
        if S.get("show_results"):
            body = H("{}<h2>{}</h2>{}", body, T("so_far"), summary())
        return app.page(request, T("thank_you"), body, plain_title=True)
    share = sheet["points"] / sheet["most"]
    words = S.get("text_good") or T("result_good") if share >= 0.8 else S.get("text_middle") or T("result_middle") if share >= 0.5 else S.get("text_low") or T("result_low")
    lines = []
    for index in MARKED:
        item, mine = QUESTIONS[index], given.get(KEYS[index], "")
        fits = mine == item["right"]
        lines.append(H('<li class="card tight"><div class="row between"><h3>{}</h3><span class="tag {}">{}</span></div><p>{}: {}</p>{}{}</li>', item["question"],
                       "good-tag" if fits else "warn-tag", T("right") if fits else T("wrong"), T("your_answer"), mine or "–",
                       "" if fits else H("<p>{}: <strong>{}</strong></p>", T("right_answer"), item["right"]), H('<div class="soft text">{}</div>', rich(item["note"])) if item.get("note") else ""))
    body = H('<section class="card center">{}<h1>{}</h1><p><a class="button quiet" href="/">{}</a></p></section><h2>{}</h2><ul class="list">{}</ul>',
             ring(sheet["points"], sheet["most"]), words, T("try_again"), T("your_answers"), lines)
    return app.page(request, T("your_result"), body, plain_title=True)


def summary(words_too: bool = False) -> list[Html]:
    cards = []
    for index, item in enumerate(QUESTIONS):
        total = one("SELECT COUNT(*) AS n FROM answers WHERE question=?", KEYS[index])["n"]
        if not item.get("answers"):
            if words_too:
                texts = rows("SELECT answer FROM answers WHERE question=? ORDER BY sheet DESC LIMIT 20", KEYS[index])
                cards.append(H('<section class="card"><h3>{}</h3><p class="soft">{}</p><ul class="list quotes">{}</ul></section>', item["question"], T("answers_count", count=total),
                               [H("<li>{}</li>", row["answer"]) for row in texts]))
            continue
        found = {row["answer"]: row["n"] for row in rows("SELECT answer,COUNT(*) AS n FROM answers WHERE question=? GROUP BY answer", KEYS[index])}
        bars = []
        for answer in item["answers"]:
            share = 100 * found.get(answer, 0) / total if total else 0
            mark = H(' <span class="tag good-tag">{}</span>', T("right")) if words_too and QUIZ and answer == item.get("right") else ""
            bars.append(H('<li><div class="row between"><span>{}{}</span><span class="soft figure">{} · {}%</span></div><div class="scale" aria-hidden="true"><svg viewBox="0 0 100 4" preserveAspectRatio="none"><rect width="{}" height="4"/></svg></div></li>',
                          answer, mark, found.get(answer, 0), round(share), f"{share:.1f}"))
        cards.append(H('<section class="card"><h3>{}</h3><p class="soft">{}</p><ul class="list">{}</ul></section>', item["question"], T("answers_count", count=total), bars))
    return cards


# ---------------------------------------------------------------- only for the owner

@app.get("/owner", owner=True)
def results(request: Request) -> Response:
    total = one("SELECT COUNT(*) AS n,AVG(CASE WHEN most>0 THEN 100.0*points/most END) AS mean FROM sheets")
    if not total["n"]:
        return app.page(request, T("results"), empty(T("nothing_yet"), T("share_quiz"), H('<p><button class="button" type="button" data-copy="/" data-done="{}">{}</button></p>', T("copied"), T("copy_link"))), wide=True)
    offset, links = pages(request, total["n"], 30)
    sheets = rows("SELECT * FROM sheets ORDER BY id DESC LIMIT 30 OFFSET ?", offset)
    figures = [H('<section class="card tight"><p class="soft">{}</p><p class="big">{}</p></section>', T("people"), total["n"])]
    if MARKED and total["mean"] is not None:
        figures.append(H('<section class="card tight"><p class="soft">{}</p><p class="big">{}%</p></section>', T("average"), round(total["mean"])))
    lines = [H('<li class="item"><a href="/result/{}">{}</a><span class="soft">{}</span>{}{}</li>', sheet["code"], sheet["name"] or T("entry", number=sheet["id"]), when(sheet["created"]),
               H('<span class="tag">{}/{}</span>', sheet["points"], sheet["most"]) if sheet["most"] else "",
               app.form(request, f"/owner/sheet/{sheet['id']}/delete", H('<button class="link" aria-label="{}">&#10005;</button>', T("delete")), cls="inline", ask=T("ask_delete"))) for sheet in sheets]
    body = H('<div class="row between"><div class="grid figures">{}</div><a class="button quiet" href="/owner/results.csv">{}</a></div><div class="grid charts">{}</div><h2>{}</h2><ul class="list">{}</ul>{}',
             figures, T("export"), summary(True), T("all_answers"), lines, links)
    return app.page(request, T("results"), body, wide=True)


@app.get("/owner/results.csv", owner=True)
def export(request: Request) -> Response:
    given: dict[int, dict[str, str]] = {}
    for row in rows("SELECT sheet,question,answer FROM answers"):
        given.setdefault(row["sheet"], {})[row["question"]] = row["answer"]
    lines = [[sheet["id"], utc(sheet["created"]), sheet["name"], f"{sheet['points']} / {sheet['most']}" if sheet["most"] else "", *[given.get(sheet["id"], {}).get(key, "") for key in KEYS]]
             for sheet in rows("SELECT * FROM sheets ORDER BY id")]
    return csv_file("results", [T("number"), T("received"), T("name"), T("points"), *[item["question"] for item in QUESTIONS]], lines)


@app.post("/owner/sheet/<number_text>/delete", owner=True)
def delete_sheet(request: Request, number_text: str) -> Response:
    if number_text.isascii() and number_text.isdigit():
        with database() as db:
            db.execute("DELETE FROM sheets WHERE id=?", (int(number_text),))
    return go("/owner", "deleted")


if __name__ == "__main__":
    app.run()
