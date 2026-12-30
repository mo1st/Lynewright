"""A calculator: fields on one side, results on the other. Nothing that people type is stored."""
from __future__ import annotations

from typing import Any

from formula import Formula
from kit import App, H, Html, Request, Response, SETTINGS as S, T, field, number, rich, safe_url, show_number

FIELDS: list[dict[str, Any]] = S["fields"]
NAMES = {item["name"] for item in FIELDS}
RESULTS: list[dict[str, Any]] = [{**item, "formula": Formula(item["formula"], NAMES)} for item in S["results"]]

app = App()


def choices(item: dict[str, Any]) -> list[tuple[str, str, float]]:
    """"Large = 25" is a choice that people see as "Large" and that counts as 25."""
    found = []
    for index, text in enumerate(item.get("choices") or []):
        label, _sign, value = text.rpartition("=")
        found.append((str(index), (label or text).strip(), number(value) or 0.0))
    return found


def read(values: dict[str, str]) -> tuple[dict[str, float], list[str], bool]:
    """The numbers for the formulas, what is wrong with them, and whether everything is filled in."""
    fields, wrong, whole = {}, [], True
    for item in FIELDS:
        name, kind = item["name"], item.get("type")
        text = values.get(name, "")[:40]
        if kind == "yes_no":
            fields[name] = 1.0 if text else 0.0
        elif kind == "choice":
            known = {key: value for key, _label, value in choices(item)}
            whole = whole and text in known
            fields[name] = known.get(text, 0.0)
        elif not text:
            whole = False
        else:
            value, low, high = number(text), number(item.get("min")), number(item.get("max"))
            if value is None:
                wrong.append(T("wrong_value", label=item["label"]))
            elif low is not None and value < low:
                wrong.append(T("at_least", label=item["label"], number=show_number(low)))
            elif high is not None and value > high:
                wrong.append(T("at_most", label=item["label"], number=show_number(high)))
            fields[name] = value or 0.0
    return fields, wrong, whole


def result(values: dict[str, str]) -> Html:
    fields, wrong, whole = read(values)
    if wrong:
        return H("{}", [H('<p class="note bad">{}</p>', text) for text in wrong])
    lines = []
    for index, item in enumerate(RESULTS):
        value = item["formula"].value(fields) if whole else None
        decimals = item.get("decimals")
        text = f"{show_number(value, int(decimals) if str(decimals or '').isdigit() else 2)} {item.get('unit') or ''}".strip() if value is not None else "–"
        main = index == len(RESULTS) - 1
        lines.append(H('<div class="{}"><dt>{}</dt><dd{}>{}</dd></div>', "main-result" if main else "side-result", item["label"], Html(' class="big"') if main else "", text))
    return H('<dl class="results">{}</dl>{}', lines, "" if whole else H('<p class="soft">{}</p>', T("fill_in")))


@app.get("/")
def calculator(request: Request) -> Response:
    asked = any(item["name"] in request.query for item in FIELDS)
    values = dict(request.query)
    if not asked:
        values = {item["name"]: ("" if item.get("type") == "yes_no" and str(item.get("default") or "").casefold() in {"", "0", "no", "false"} else str(item.get("default") or "")) for item in FIELDS}
        for item in FIELDS:
            if item.get("type") == "choice":
                values[item["name"]] = next((key for key, label, _value in choices(item) if label == item.get("default")), choices(item)[0][0] if choices(item) else "")
    if request.headers.get("X-Part") == "result":
        return Response(result(values))
    inputs = []
    for item in FIELDS:
        name, value, label = item["name"], values.get(item["name"], ""), item["label"] + (f" ({item['unit']})" if item.get("unit") else "")
        if item.get("type") == "yes_no":
            inputs.append(field(name, label, value, kind="checkbox"))
        elif item.get("type") == "choice":
            options = [(key, text) for key, text, _value in choices(item)]
            inputs.append(field(name, label, value, kind="radio" if len(options) <= 4 else "select", required=True, options=options))
        else:
            inputs.append(field(name, label, value, required=True, help=item.get("help") or "", limit=40, attributes=' inputmode="decimal" autocomplete="off"'))
    contact = S.get("button_text") and S.get("button_link")
    body = H('<div class="hero"><h1>{}</h1>{}</div><div class="split even"><section class="card">'
             '<form class="form" action="/" data-live="result">{}<button class="button">{}</button></form></section>'
             '<section class="card sticky"><h2>{}</h2><div id="result" class="form" aria-live="polite">{}</div>{}'
             '<p class="row no-print"><button class="button quiet little" type="button" data-print>{}</button></p></section></div>{}',
             S["title"], H('<div class="lead text">{}</div>', rich(S["intro"])) if S.get("intro") else "", inputs, S.get("calculate") or T("calculate"),
             S.get("result_title") or T("result"), result(values), H('<p><a class="button" href="{}">{}</a></p>', safe_url(S["button_link"]), S["button_text"]) if contact else "",
             T("print"), H('<div class="soft text">{}</div>', rich(S["note"])) if S.get("note") else "")
    return app.page(request, S["title"], body, wide=True, plain_title=True)


@app.get("/owner", owner=True)
def owner(request: Request) -> Response:
    lines = [H('<tr><td>{}</td><td><code dir="ltr">{}</code></td></tr>', item["label"], item["formula"]) for item in S["results"]]
    return app.page(request, T("formulas"), H('<section class="card"><p class="soft">{}</p><div class="scroll"><table><tbody>{}</tbody></table></div></section><p class="end"><a class="soft" href="/owner/password">{}</a></p>',
                                              T("formulas_text"), lines, T("password_change")))


if __name__ == "__main__":
    app.run()
