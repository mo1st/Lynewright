"""Every starter is started as a real program and used through its web pages, with several sets of answers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, timedelta
import html
import http.client
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
from urllib.parse import urlencode

import jsonschema
import pytest

from app.services import ideas_starters as starters
from app.services.app_setup import inspect_source
from app.services.platform_services import PlatformNotFoundError, PlatformValidationError

EVIL = '<script>alert("x")</script>'
ARABIC = "\u0646\u0627\u062f\u064a \u0627\u0644\u0642\u0631\u0627\u0621\u0629"
PASSWORD = "a long password"
PICTURE = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64

ANSWERS: dict[str, tuple[str, dict[str, Any]]] = {
    "collect-plain": ("collect", {"name": "Garden club", "title": f"Join {EVIL}", "states": ["New", "Done"]}),
    "collect-booking": ("collect", {**starters.defaults("collect", example="booking"), "name": "Lessons", "closed_days": ["sun"]}),
    "collect-arabic": ("collect", {**starters.defaults("collect", language="ar", example="sign-up"), "name": ARABIC}),
    "website-plain": ("website", {"name": "Green bakery", "intro": f"Bread {EVIL}", "phone": "+00 123 456", "button_link": "https://www.example.com/order"}),
    "website-arabic": ("website", {"name": ARABIC, "intro": ARABIC, "language": "ar"}),
    "catalogue-orders": ("catalogue", {"name": "Soap", "currency": "DH", "items": [{"name": f"Rose {EVIL}", "price": "12,50", "kind": "Bars"}, {"name": "Mint", "price": 8, "kind": "Bars"},
                                                                                {"name": "Gift box", "kind": "Boxes"}]}),
    "catalogue-show": ("catalogue", {"name": "Museum", "orders": False}),
    "tracker-stock": ("tracker", {"name": "Store room", "way": "add", "things": [{"name": "Screws", "unit": "pieces", "low": 10}]}),
    "tracker-weight": ("tracker", {"name": "Weight", "language": "de", "things": [{"name": "Gewicht", "unit": "kg", "goal": 70}]}),
    "quiz": ("quiz", {"name": "Planets", "questions": [{"question": f"Largest? {EVIL}", "answers": ["Mars", "Jupiter"], "right": "jupiter", "note": "By far"},
                                                       {"question": "Is Pluto one?", "answers": "yes, no", "right": "no"}]}),
    "survey": ("quiz", {"name": "Lunch", "kind": "survey", "show_results": True, "ask_name": True,
                        "questions": [{"question": "Good?", "answers": "yes, no"}, {"question": "What is missing?", "required": False}]}),
    "calculator": ("calculator", {"name": "Paint", "fields": [{"label": "Room length", "unit": "m"}, {"label": "Width", "min": 0}, {"label": "Kind", "type": "choice", "choices": "Simple = 2, Fine = 3"},
                                                               {"label": "Express", "type": "yes_no"}],
                                 "results": [{"label": "Price", "formula": "Room length * width * kind + if(Express; 20; 0)", "unit": "EUR"}]}),
    "small-api": ("small-api", {"name": "Tools", "thing": "tools", "fields": [{"name": "name", "type": "text", "required": True}, {"name": "price", "type": "number"}, {"name": "since", "type": "date"}]}),
    "small-api-open": ("small-api", {"name": "Open", "key_for": "write"}),
}


class Browser:
    """A very small browser: it keeps cookies and sends the forms as they stand in the page."""

    def __init__(self, port: int) -> None:
        self.port, self.cookies = port, {}

    def ask(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        link = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        sent = dict(headers or {})
        if self.cookies:
            sent["Cookie"] = "; ".join(f"{key}={value}" for key, value in self.cookies.items())
        link.request(method, path, body, sent)
        answer = link.getresponse()
        data = answer.read()
        for cookie in answer.headers.get_all("Set-Cookie") or []:
            key, _, value = cookie.split(";")[0].partition("=")
            self.cookies[key] = value
        link.close()
        return answer.status, {key.lower(): value for key, value in answer.getheaders()}, data

    def get(self, path: str, status: int = 200) -> str:
        found, _, body = self.ask("GET", path)
        assert found == status, (path, found, body[-600:])
        return body.decode("utf-8")

    def send(self, page: str, action: str, values: dict[str, Any], *, status: int = 303, files: dict[str, bytes] | None = None) -> str:
        """Send the form with this address from a page. Returns the next address, or the page that came back."""
        form = next(part for part in re.findall(r"<form.*?</form>", page, re.S) if f'action="{action}"' in part)
        hidden = {html.unescape(name): html.unescape(value) for name, value in re.findall(r'<input type="hidden" name="([^"]*)" value="([^"]*)"', form)}
        if files:
            mark = "edge"
            body = b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode() for key, value in {**hidden, **values}.items())
            body += b"".join(f'--{mark}\r\nContent-Disposition: form-data; name="{key}"; filename="p.png"\r\nContent-Type: image/png\r\n\r\n'.encode() + value + b"\r\n" for key, value in files.items())
            kind, body = f"multipart/form-data; boundary={mark}", body + f"--{mark}--\r\n".encode()
        else:
            kind, body = "application/x-www-form-urlencoded", urlencode({**hidden, **values}).encode()
        found, headers, answer = self.ask("POST", action, body, {"Content-Type": kind, "Sec-Fetch-Site": "same-origin"})
        assert found == status, (action, found, answer.decode()[-900:])
        return headers["location"] if found == 303 else answer.decode()

    def become_owner(self) -> None:
        assert self.send(self.get("/sign-in"), "/sign-in", {"password": PASSWORD, "repeat": PASSWORD}) == "/owner"


class Program:
    def __init__(self, folder: Path, name: str) -> None:
        self.starter, self.answers = ANSWERS[name]
        self.code, self.data = folder / "code", folder / "kept"
        self.code.mkdir(parents=True)
        for file, text in starters.starter_files(self.starter, self.answers).items():
            (self.code / file).write_text(text, encoding="utf-8")
        self.process: subprocess.Popen[str] | None = None
        self.start()

    def start(self, **more: str) -> None:
        environment = {key: value for key, value in os.environ.items() if key.upper() in {"SYSTEMROOT", "PATH", "TEMP", "TMP", "LANG"}}
        self.process = subprocess.Popen([sys.executable, "app.py"], cwd=self.code, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                        env={**environment, "PORT": "0", "HOST": "127.0.0.1", "DATA_DIR": str(self.data), "PYTHONDONTWRITEBYTECODE": "1", **more})
        lines = []
        for line in self.process.stdout:  # type: ignore[union-attr]
            lines.append(line)
            if line.startswith("Ready on port "):
                self.port = int(line.split()[-1])
                return
        raise AssertionError("".join(lines))

    def stop(self) -> None:
        if self.process is not None:
            self.process.kill()
            self.process.communicate()

    def browser(self) -> Browser:
        return Browser(self.port)


@pytest.fixture(scope="module")
def programs(tmp_path_factory: pytest.TempPathFactory) -> Any:
    folder = tmp_path_factory.mktemp("apps")
    with ThreadPoolExecutor(8) as pool:
        found = dict(zip(ANSWERS, pool.map(lambda name: Program(folder / name, name), ANSWERS)))
    yield found
    for program in found.values():
        program.stop()


# ---- all of them


@pytest.mark.parametrize("name", ANSWERS)
def test_it_answers_and_is_safe_from_the_first_moment(programs: dict[str, Program], name: str) -> None:
    program, visitor = programs[name], programs[name].browser()
    assert json.loads(visitor.get("/health"))["status"] == "ok"
    for check in starters.starter_checks(program.starter, program.answers):
        status, headers, body = visitor.ask(check["request"]["method"], check["request"]["path"])
        wanted = check["expect"]
        assert status in (wanted["status"] if isinstance(wanted["status"], list) else [wanted["status"]]), check
        assert wanted.get("contains", "") in html.unescape(body.decode()), check
        assert headers["x-content-type-options"] == "nosniff" and "default-src 'none'" in headers["content-security-policy"]
    status, _, body = visitor.ask("GET", "/")
    page = body.decode()
    assert EVIL not in page
    language = program.answers.get("language", "en")
    assert status in {200, 303} and (status == 303 or (f'lang="{language}"' in page and f'dir="{"rtl" if language == "ar" else "ltr"}"' in page))
    assert visitor.ask("GET", "/nothing-here")[0] == 404
    for path in ("/../kit.py", "/kit.py", "/settings.json", "/files/../kit.sqlite3", "/files/..%2f..%2fapp.py"):
        assert visitor.ask("GET", path)[0] in {400, 404}, path
    assert visitor.ask("GET", "/owner")[0] == 303, "the area of the owner needs a sign-in"


@pytest.mark.parametrize("starter", [item["id"] for item in starters.starters() if item["kind"] == "app"])
def test_its_plan_is_found_without_a_question_that_must_be_answered(starter: str) -> None:
    answers = next(answers for used, answers in ANSWERS.values() if used == starter)
    found = inspect_source(starters.starter_files(starter, answers))
    assert found.plan is not None and not [item for item in found.questions if not item.get("optional")]
    plan = found.plan
    assert (plan.kind, plan.port, list(plan.hosts)) == ("service", 8080, [])
    assert plan.argv[-1] == "app.py" and plan.data_path == "/data" and plan.health.path == "/health"


def test_the_password_is_set_once_and_protected(programs: dict[str, Program]) -> None:
    program = programs["catalogue-show"]
    owner, stranger = program.browser(), program.browser()
    assert "8" in owner.send(owner.get("/sign-in"), "/sign-in", {"password": "short", "repeat": "short"}, status=400)
    owner.send(owner.get("/sign-in"), "/sign-in", {"password": PASSWORD, "repeat": "another one"}, status=400)
    assert json.loads(stranger.get("/health"))["owner_set"] is False
    owner.become_owner()
    assert json.loads(stranger.get("/health")) == {"status": "ok", "owner_set": True}
    owner.get("/owner/items")
    assert PASSWORD.encode() not in b"".join(path.read_bytes() for path in program.data.rglob("*") if path.is_file())
    page = stranger.get("/sign-in")
    assert 'name="repeat"' not in page
    for _ in range(12):
        status = stranger.ask("POST", "/sign-in", urlencode({**dict(re.findall(r'type="hidden" name="([^"]*)" value="([^"]*)"', page)), "password": "wrong one"}).encode(),
                              {"Content-Type": "application/x-www-form-urlencoded"})[0]
    assert status == 429 and not stranger.cookies.get("owner")
    # A form from another website, or without the hidden mark, is refused.
    body = b"name=Stolen&state=shown"
    assert owner.ask("POST", "/owner/item/new", body, {"Content-Type": "application/x-www-form-urlencoded"})[0] in {400, 403}
    assert owner.ask("POST", "/owner/item/new", body, {"Content-Type": "application/x-www-form-urlencoded", "Sec-Fetch-Site": "cross-site"})[0] == 403
    owner.send(owner.get("/owner/items"), "/sign-out", {})
    assert owner.ask("GET", "/owner/items")[0] == 303


def test_a_stranger_cannot_shut_the_owner_out(tmp_path: Path) -> None:
    program = Program(tmp_path, "catalogue-show")
    try:
        owner, other_browser, stranger = program.browser(), program.browser(), program.browser()
        owner.become_owner()
        hidden = dict(re.findall(r'type="hidden" name="([^"]*)" value="([^"]*)"', stranger.get("/sign-in")))

        def flood(tries: int, address: str = "") -> list[int]:
            # Through the gateway of the app helper all of them may come from one address, as here.
            return [stranger.ask("POST", "/sign-in", urlencode({**hidden, "password": f"wrong {number}"}).encode(), {
                "Content-Type": "application/x-www-form-urlencoded", "X-Forwarded-For": address.format(number) or "203.0.113.7"})[0] for number in range(tries)]

        answers = flood(40)
        assert answers[:8] == [403] * 8 and answers.count(429) >= 25
        # The owner who is signed in goes on, may change the password, and comes back in the same browser.
        owner.get("/owner/items")
        owner.send(owner.get("/owner/password"), "/owner/password", {"old": PASSWORD, "password": PASSWORD, "repeat": PASSWORD})
        owner.send(owner.get("/owner/items"), "/sign-out", {})
        assert "owner" not in owner.cookies or not owner.cookies["owner"]
        flood(10)
        assert owner.send(owner.get("/sign-in"), "/sign-in", {"password": PASSWORD}) == "/owner"
        # A mark that somebody made up does not count as such a browser.
        stranger.cookies["known"] = "a" * 24 + "." + "b" * 64
        assert flood(3) == [429] * 3
        # In a new browser it takes a few seconds and not minutes, even with the same address.
        time.sleep(5.5)
        assert other_browser.send(other_browser.get("/sign-in"), "/sign-in", {"password": PASSWORD}) == "/owner"
        # Many addresses do not make it quick to guess.
        assert flood(60, "198.51.100.{}").count(403) <= 40
    finally:
        program.stop()


def test_everything_is_kept_after_a_restart_and_a_forgotten_password_can_be_reset(tmp_path: Path) -> None:
    program = Program(tmp_path / "one", "website-plain")
    try:
        owner = program.browser()
        owner.become_owner()
        page = owner.get("/owner")
        owner.send(page, "/owner", {"title": "New words", "intro": "Changed"})
        program.stop()
        program.start()
        again = Browser(program.port)
        again.cookies = owner.cookies
        assert "New words" in again.get("/") and again.ask("GET", "/owner")[0] == 200
        program.stop()
        program.start(OWNER_RESET="once")
        fresh = Browser(program.port)
        fresh.become_owner()
        assert "New words" in fresh.get("/")
        program.stop()
        program.start(OWNER_RESET="once")
        assert 'name="repeat"' not in Browser(program.port).get("/sign-in"), "the same word works only once"
    finally:
        program.stop()


# ---- one by one


def test_a_form_fills_the_private_list(programs: dict[str, Program]) -> None:
    visitor, owner = programs["collect-plain"].browser(), programs["collect-plain"].browser()
    page = visitor.get("/")
    problem = visitor.send(page, "/", {"f0": "Kim", "f1": "no address", "f2": "Kept text"}, status=400)
    assert "Email" in problem and "Kept text" in problem
    sent = visitor.send(page, "/", {"f0": f"=1+1 {EVIL}", "f1": "kim@example.com", "f2": "Hello\nyou"})
    assert re.match(r"/sent/[\w-]{20,}", sent) and EVIL not in visitor.get(sent)
    visitor.get("/sent/unknown-code-that-nobody-has", 404)
    owner.become_owner()
    listed = owner.get("/owner")
    assert "kim@example.com" in listed and EVIL not in listed
    assert "kim@example.com" not in owner.get("/owner?q=nothing-like-this") and "kim@example.com" in owner.get("/owner?q=KIM")
    entry = re.search(r'href="(/owner/entry/\d+)', listed).group(1)  # type: ignore[union-attr]
    owner.send(owner.get(entry), entry, {"state": "Done", "note": "Called back"})
    assert "kim@example.com" in owner.get("/owner?state=Done") and "kim@example.com" not in owner.get("/owner?state=New")
    assert "Done" in visitor.get(sent)
    status, headers, body = owner.ask("GET", "/owner/list.csv")
    rows = list(csv.reader(io.StringIO(body.decode("utf-8-sig"))))
    assert status == 200 and "attachment" in headers["content-disposition"] and "Called back" in rows[1]
    assert not any(cell.startswith("=") for row in rows for cell in row), "a table program must not run it"
    owner.send(owner.get(entry), f"{entry}/delete", {})
    assert owner.ask("GET", entry)[0] == 404


def test_a_taken_time_cannot_be_booked_twice(programs: dict[str, Program]) -> None:
    visitor = programs["collect-booking"].browser()
    day = date.today() + timedelta(days=7)
    day += timedelta(days=day.weekday() == 6)
    page = visitor.get("/")
    values = {"f0": "Kim", "f1": "+00 123 456", "f2": day.isoformat(), "f3": "09:30"}
    with ThreadPoolExecutor(6) as pool:
        def book(_: int) -> int:
            one = programs["collect-booking"].browser()
            form = one.get("/")
            hidden = dict(re.findall(r'type="hidden" name="([^"]*)" value="([^"]*)"', form))
            return one.ask("POST", "/", urlencode({**hidden, **values}).encode(), {"Content-Type": "application/x-www-form-urlencoded"})[0]
        results = list(pool.map(book, range(6)))
    assert sorted(results) == [303, 400, 400, 400, 400, 400] or (results.count(303), len(set(results))) == (1, 2)
    assert "09:30" in visitor.get(f"/taken?day={day.isoformat()}")
    sunday = day + timedelta(days=6 - day.weekday())
    visitor.send(page, "/", {**values, "f2": sunday.isoformat()}, status=400)
    visitor.send(page, "/", {**values, "f3": "09:31"}, status=400)
    visitor.send(page, "/", {**values, "f3": "10:00"})


def test_a_website_is_changed_in_the_browser(programs: dict[str, Program]) -> None:
    owner = programs["website-plain"].browser()
    front = owner.get("/")
    assert "https://www.example.com/order" in front and 'href="/about-us"' in front and "Write here who you are" in owner.get("/about-us")
    owner.become_owner()
    page = owner.get("/owner")
    part = re.search(r'href="(/owner/part/\d+)', page).group(1)  # type: ignore[union-attr]
    form = owner.get(part)
    owner.send(form, part, {"title": "Who we are", "text": "# Small\n- one\n- two\n\njavascript: no", "style": "text", "own_page": "1"}, files={"picture": PICTURE})
    changed = owner.get("/who-we-are") if owner.ask("GET", "/who-we-are")[0] == 200 else owner.get("/about-us")
    picture = re.search(r'src="(/files/[^"]+)"', changed).group(1)  # type: ignore[union-attr]
    status, headers, body = programs["website-plain"].browser().ask("GET", picture)
    assert (status, headers["content-type"], body) == (200, "image/png", PICTURE) and "<li>" in changed
    owner.send(owner.get(part), part, {"title": "Who we are", "text": "x"}, status=400, files={"picture": b"<svg onload=alert(1)>"})


def test_an_order_reaches_the_owner(programs: dict[str, Program]) -> None:
    visitor, owner = programs["catalogue-orders"].browser(), programs["catalogue-orders"].browser()
    page = visitor.get("/")
    assert "12.50" in page or "12,50" in page
    assert "Mint" not in visitor.get("/?q=rose") and "Gift box" not in visitor.get("/?kind=Bars")
    item = re.search(r'href="(/item/\d+)', visitor.get("/?q=mint")).group(1)  # type: ignore[union-attr]
    sent = visitor.send(visitor.get(item), item, {"amount": "3", "name": "Kim", "contact": "kim@example.com", "message": ""})
    assert "24" in visitor.get(sent)
    visitor.send(visitor.get(item), item, {"amount": "-3", "name": "Kim", "contact": "x"}, status=400)
    owner.become_owner()
    assert "Mint" in owner.get("/owner") and b"kim@example.com" in owner.ask("GET", "/owner/orders.csv")[2]
    owner.send(owner.get("/owner/item/new"), "/owner/item/new", {"name": "Lemon", "price": "5", "text": "", "kind": "Bars", "state": "shown"})
    assert "Lemon" in visitor.get("/")
    plain = programs["catalogue-show"].browser()
    assert plain.ask("GET", "/")[0] == 200


def test_a_stock_goes_up_and_down_and_warns(programs: dict[str, Program]) -> None:
    owner = programs["tracker-stock"].browser()
    owner.become_owner()
    page = owner.get("/")
    thing = re.search(r'name="thing"[^>]*>.*?<option value="(\d+)"', page, re.S).group(1)  # type: ignore[union-attr]
    today = date.today().isoformat()
    for amount in ("20", "-12.5"):
        owner.send(owner.get("/"), "/records", {"thing": thing, "amount": amount, "day": today, "note": ""})
    page = owner.get("/")
    assert "7.5" in page and "Running low" in page and "<svg" in page
    owner.send(page, "/records", {"thing": thing, "amount": "many", "day": today}, status=400)
    assert b"-12.5" in owner.ask("GET", "/records.csv")[2]
    german = programs["tracker-weight"].browser()
    german.become_owner()
    form = german.get("/")
    german.send(form, "/records", {"thing": re.search(r'<option value="(\d+)"', form).group(1), "amount": "71,5", "day": today})  # type: ignore[union-attr]
    assert "71" in german.get("/") and "Ziel erreicht" not in german.get("/")
    german.send(german.get("/"), "/records", {"thing": "1", "amount": "69", "day": today})
    assert "Ziel erreicht" in german.get("/"), "a goal below the first number is reached from above"


def test_a_quiz_counts_points_and_a_survey_counts_opinions(programs: dict[str, Program]) -> None:
    visitor = programs["quiz"].browser()
    page = visitor.get("/")
    assert "By far" not in page and "jupiter" not in page, "the page must not give the answer away"
    visitor.send(page, "/", {"q0": "1"}, status=400)
    result = visitor.get(visitor.send(page, "/", {"q0": "1", "q1": "0"}))
    assert "1 of 2" in html.unescape(result) and "By far" in result
    survey, owner = programs["survey"].browser(), programs["survey"].browser()
    code = survey.send(survey.get("/"), "/", {"q0": "0", "q1": EVIL, "name": "Kim"})
    assert EVIL not in survey.get(code) and "alert" not in survey.get(code), "texts of others are only for the owner"
    owner.become_owner()
    assert "100" in owner.get("/owner") and EVIL not in owner.get("/owner")
    assert "Kim" in owner.ask("GET", "/owner/results.csv")[2].decode("utf-8-sig")


def test_a_calculator_uses_its_formula(programs: dict[str, Program]) -> None:
    visitor = programs["calculator"].browser()
    page = visitor.get("/")
    choice = re.search(r'value="([^"]*)"[^>]*>\s*(?:<span>)?Fine', page).group(1)  # type: ignore[union-attr]
    status, _, body = visitor.ask("GET", "/?" + urlencode({"room_length": "2,5", "width": "4", "kind": choice, "express": "1", "go": "1"}))
    assert status == 200 and "50" in re.sub(r"<[^>]+>", " ", body.decode())
    assert visitor.ask("GET", "/?" + urlencode({"room_length": "1e999", "width": "x", "kind": "9"}))[0] == 200


def test_the_api_keeps_records_and_describes_itself(programs: dict[str, Program]) -> None:
    owner = programs["small-api"].browser()
    program = programs["small-api"].browser()
    assert program.ask("GET", "/api/tools")[0] == 401
    owner.become_owner()
    shown = owner.send(owner.get("/owner"), "/owner/key", {}, status=200)
    key = re.search(r"<code>(key_[\w-]{30,})</code>", shown).group(1)  # type: ignore[union-attr]
    assert key not in owner.get("/owner"), "it is shown only once"
    call = {"X-API-Key": key, "Content-Type": "application/json"}

    def ask(method: str, path: str, value: Any = None) -> tuple[int, Any]:
        found, _, answer = program.ask(method, path, json.dumps(value).encode() if value is not None else None, call)
        return found, json.loads(answer)

    status, made = ask("POST", "/api/tools", {"name": "Saw", "price": 12.5, "since": "2030-01-31"})
    assert status == 201 and made["name"] == "Saw"
    assert ask("POST", "/api/tools", {"price": 1})[0] in {400, 422} and ask("POST", "/api/tools", {"name": "x", "other": 1})[0] in {400, 422}
    assert ask("PATCH", f"/api/tools/{made['id']}", {"price": 9})[1]["price"] == 9
    assert ask("GET", "/api/tools?search=saw")[1]["items"][0]["price"] == 9
    assert ask("DELETE", f"/api/tools/{made['id']}")[0] == 200 and ask("GET", f"/api/tools/{made['id']}")[0] == 404
    status, document = ask("GET", "/openapi.json")
    assert status == 200 and document["openapi"].startswith("3.") and set(document["paths"]) == {"/api/tools", "/api/tools/{id}"}
    for path in document["paths"].values():
        for operation in (value for value in path.values() if isinstance(value, dict)):
            assert operation["operationId"] and operation["responses"]
    schema = next(iter(document["components"]["schemas"].values()))
    jsonschema.Draft202012Validator.check_schema(schema)
    reader = programs["small-api-open"].browser()
    assert reader.ask("GET", "/api/items")[0] == 200 and reader.ask("POST", "/api/items", b"{}", {"Content-Type": "application/json"})[0] == 401


# ---- choosing and answering


@pytest.mark.parametrize(("text", "starter", "example"), [
    ("I want people to book an appointment at my hair salon", "collect", "booking"), ("Kunden sollen online Termine buchen", "collect", "booking"),
    ("\u0623\u0631\u064a\u062f \u062d\u062c\u0632 \u0645\u0648\u0627\u0639\u064a\u062f", "collect", "booking"), ("a website for my bakery", "website", ""), ("an online shop for handmade soap", "catalogue", ""),
    ("track my stock of screws", "tracker", "stock"), ("un sondage pour mes clients", "quiz", "survey"), ("a calculator for paint", "calculator", ""),
    ("a JSON API that stores tools", "small-api", ""), ("watch a web page and tell me when it changes", "watch-page", ""), ("a summary of the news every morning", "daily-summary", ""),
    ("a checklist that I approve each day", "check-list", "")])
def test_words_find_the_starter(text: str, starter: str, example: str) -> None:
    found = starters.suggest(text)
    assert 1 <= len(found) <= 3 and (found[0]["id"], found[0]["example"]) == (starter, example)


def test_an_unknown_wish_is_not_guessed() -> None:
    assert starters.suggest("something nice for grandmother") == []
    assert all(item["fit"] == "maybe" for item in starters.suggest("a website with a quiz and an online shop"))


def test_every_text_of_the_kit_is_there_in_every_language() -> None:
    words = json.loads((starters.STARTER_FOLDER / "kit" / "words.json").read_text(encoding="utf-8"))
    assert {item["id"] for item in starters.LANGUAGES} - {""} == set(words)
    assert all(set(texts) == set(words["en"]) and all(texts.values()) for texts in words.values())


@pytest.mark.parametrize(("starter", "answers", "question"), [
    ("collect", {"name": "x", "fields": [{"label": "Which?", "type": "choice"}]}, "fields"), ("collect", {"name": "x", "colour": "red;}"}, "colour"),
    ("collect", {"name": "x", "fields": [{"label": "A"}, {"label": "a"}]}, "fields"), ("collect", {"fields": [{"label": "A"}]}, "name"),
    ("collect", {"name": "x", "first_time": "25:00"}, "first_time"), ("website", {"name": "x", "intro": "x", "button_link": "javascript:alert(1)"}, "button_link"),
    ("quiz", {"name": "x", "questions": [{"question": "a", "answers": "b, c", "right": "d"}]}, "questions"), ("quiz", {"name": "x"}, "questions"),
    ("calculator", {"name": "x", "fields": [{"label": "a"}], "results": [{"label": "r", "formula": "__import__('os')"}]}, "results"),
    ("small-api", {"name": "x", "thing": "a b/c"}, "thing"), ("watch-page", {"name": "x", "url": "https://www.example.com", "about": "{{run.vars.x}}"}, "about")])
def test_wrong_answers_are_named(starter: str, answers: dict[str, Any], question: str) -> None:
    with pytest.raises(starters.AnswerProblems) as caught:
        starters.check_answers(starter, answers)
    assert question in caught.value.problems


def test_unknown_names_are_refused() -> None:
    with pytest.raises(PlatformNotFoundError):
        starters.starter_files("../kit", {})
    with pytest.raises(PlatformValidationError):
        starters.starter_files("collect", {"name": "x", "settings": {}})
    with pytest.raises(PlatformValidationError):
        starters.starter_files("check-list", {"name": "x", "points": "a"})


def test_answers_stay_data() -> None:
    plain, evil = (starters.starter_files("website", {"name": name, "intro": name}) for name in ("Plain", '"}}; import os #{{name}}'))
    assert {name for name in plain if plain[name] != evil[name]} == {"settings.json"}
    assert json.loads(evil["settings.json"])["name"] == '"}}; import os #{{name}}'
