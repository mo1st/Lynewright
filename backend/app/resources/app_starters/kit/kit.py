"""A small web kit for the starter apps: pages, forms, a private area and a database.

It needs nothing but Python. The texts and choices of a person are in settings.json, never in the code.
Everything the program writes goes to one folder: DATA_DIR, or /data when that exists.
"""
from __future__ import annotations

import base64
import csv
import hashlib
import hmac
import html
import io
import json
import math
import os
import re
import secrets
import signal
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
SETTINGS: dict[str, Any] = json.loads((HERE / "settings.json").read_text(encoding="utf-8"))
WORDS: dict[str, dict[str, str]] = json.loads((HERE / "words.json").read_text(encoding="utf-8"))
RIGHT_TO_LEFT = {"ar", "arc", "ckb", "dv", "fa", "he", "ps", "sd", "ug", "ur", "yi"}
LANGUAGE = re.sub(r"[^A-Za-z0-9-]", "", str(SETTINGS.get("language") or "en"))[:20] or "en"
DIRECTION = "rtl" if LANGUAGE.split("-")[0].lower() in RIGHT_TO_LEFT else "ltr"

MAX_FORM = 256_000
MAX_UPLOAD = 6_000_000
MAX_FILES_BYTES = 500_000_000
SESSION_SECONDS = 14 * 24 * 3600
KNOWN_SECONDS = 365 * 24 * 3600
FORM_SECONDS = 12 * 3600
MIN_PASSWORD = 8


# ---------------------------------------------------------------- words and safe HTML

def T(key: str, **values: Any) -> str:
    """A text of the program: the person's own wording first, then the language, then English."""
    own = SETTINGS.get("texts") or {}
    text = own.get(key) or WORDS.get(LANGUAGE.split("-")[0].lower(), {}).get(key) or WORDS["en"].get(key) or key
    for name, value in values.items():
        text = text.replace("{" + name + "}", str(value))
    return text


class Html(str):
    """Text that is already safe to put into a page."""


def esc(value: Any) -> Html:
    if isinstance(value, Html):
        return value
    if isinstance(value, (list, tuple)):
        return Html("".join(esc(item) for item in value))
    if value is None or value is False:
        return Html("")
    return Html(html.escape(str(value), quote=True))


def H(template: str, *args: Any, **values: Any) -> Html:
    """Fill a template. Every value is escaped, except one that is Html already."""
    return Html(template.format(*[esc(item) for item in args], **{key: esc(item) for key, item in values.items()}))


def safe_url(value: Any) -> str:
    text = str(value or "").strip()
    if re.match(r"^(https?://|mailto:|tel:)", text, re.IGNORECASE) or re.match(r"^/(?!/)", text):
        return text
    if re.fullmatch(r"[\w.-]+\.[A-Za-z]{2,}(/\S*)?", text):
        return "https://" + text
    return "#"


def rich(text: Any) -> Html:
    """Plain text with paragraphs, "- " lists, "# " headings and web addresses. No other markup."""
    def links(line: str) -> str:
        parts = re.split(r"(https?://[^\s<>\"']+)", line)
        return "".join(H('<a href="{}" rel="noopener">{}</a>', part, re.sub(r"^https?://", "", part)) if index % 2 else esc(part)
                       for index, part in enumerate(parts))

    blocks = []
    for block in re.split(r"\n\s*\n", str(text or "").replace("\r\n", "\n").strip()):
        lines = [line.strip() for line in block.split("\n") if line.strip()]
        while lines:
            if lines[0].startswith("# "):
                blocks.append(f"<h3>{links(lines.pop(0)[2:])}</h3>")
            elif lines[0].startswith("- "):
                items = []
                while lines and lines[0].startswith("- "):
                    items.append(f"<li>{links(lines.pop(0)[2:])}</li>")
                blocks.append(f"<ul>{''.join(items)}</ul>")
            else:
                words = []
                while lines and not lines[0].startswith(("# ", "- ")):
                    words.append(links(lines.pop(0)))
                blocks.append(f"<p>{'<br>'.join(words)}</p>")
    return Html("".join(blocks))


# ---------------------------------------------------------------- colours

def _rgb(value: str) -> tuple[float, float, float]:
    return tuple(int(value[index:index + 2], 16) / 255 for index in (1, 3, 5))  # type: ignore[return-value]


def _light(rgb: tuple[float, float, float]) -> float:
    red, green, blue = (part / 12.92 if part <= 0.04045 else ((part + 0.055) / 1.055) ** 2.4 for part in rgb)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast(one: tuple[float, float, float], two: tuple[float, float, float]) -> float:
    first, second = sorted((_light(one), _light(two)), reverse=True)
    return (first + 0.05) / (second + 0.05)


def _readable(rgb: tuple[float, float, float], ground: tuple[float, float, float], target: float) -> tuple[float, float, float]:
    """The same colour, moved towards black or white until it can be read on the ground."""
    goal = 0.0 if _light(ground) > 0.3 else 1.0
    for step in range(41):
        mixed = tuple(part + (goal - part) * step / 40 for part in rgb)
        if _contrast(mixed, ground) >= target:  # type: ignore[arg-type]
            return mixed  # type: ignore[return-value]
    return (goal, goal, goal)


def _hex(rgb: tuple[float, float, float]) -> str:
    return "#" + "".join(f"{round(part * 255):02x}" for part in rgb)


def colours() -> str:
    """The chosen colour as style variables that can be read on light and on dark ground."""
    chosen = str(SETTINGS.get("colour") or "")
    base = _rgb(chosen) if re.fullmatch(r"#[0-9a-fA-F]{6}", chosen) else _rgb("#4f46e5")
    white, dark = (1.0, 1.0, 1.0), _rgb("#171a21")
    fill = _readable(base, white, 3.2)
    fill_dark = _readable(base, dark, 3.2)

    def on(colour: tuple[float, float, float]) -> str:
        return "#ffffff" if _contrast(colour, white) >= _contrast(colour, _rgb("#10131a")) else "#10131a"

    fill = fill if on(fill) == "#10131a" else _readable(fill, white, 4.5)
    return (f":root{{--accent-l:{_hex(fill)};--on-accent-l:{on(fill)};--link-l:{_hex(_readable(base, _rgb('#f6f7f9'), 4.8))};"
            f"--accent-d:{_hex(fill_dark)};--on-accent-d:{on(fill_dark)};--link-d:{_hex(_readable(base, _rgb('#1e222b'), 6.0))}}}\n")


# ---------------------------------------------------------------- data

def _data_folder() -> Path:
    chosen = os.environ.get("DATA_DIR")
    folder = Path(chosen) if chosen else (Path("/data") if os.path.isdir("/data") and os.access("/data", os.W_OK) else HERE / "data")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


DATA = _data_folder()
FILES = DATA / "files"


@contextmanager
def database() -> Iterator[sqlite3.Connection]:
    """One short piece of work on the database. It is saved at the end, or not at all after an error."""
    connection = sqlite3.connect(DATA / "app.db", timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys=ON")
        with connection:
            yield connection
    finally:
        connection.close()


def rows(sql: str, *values: Any) -> list[sqlite3.Row]:
    with database() as db:
        return db.execute(sql, values).fetchall()


def one(sql: str, *values: Any) -> sqlite3.Row | None:
    with database() as db:
        return db.execute(sql, values).fetchone()


def change(sql: str, *values: Any) -> int:
    """Run one change and return the new id, or the number of changed rows."""
    with database() as db:
        cursor = db.execute(sql, values)
        return int(cursor.lastrowid or 0) if sql.lstrip()[:6].upper() == "INSERT" else cursor.rowcount


def recall(key: str, default: Any = None) -> Any:
    row = one("SELECT value FROM kit_values WHERE key=?", key)
    return json.loads(row["value"]) if row else default


def remember(key: str, value: Any) -> None:
    change("INSERT INTO kit_values(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
           key, json.dumps(value, ensure_ascii=False))


def now() -> int:
    return int(time.time())


def utc(moment: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(moment))


def when(moment: int, *, day_only: bool = False) -> Html:
    """A moment as text. The page shows it in the time zone of the reader."""
    text = time.strftime("%Y-%m-%d" if day_only else "%Y-%m-%d %H:%M", time.gmtime(moment))
    return H('<time data-local="{}" datetime="{}">{}</time>', "day" if day_only else "minute",
             time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(moment)), text)


def number(value: Any) -> float | None:
    """A number as people write it: 1234.5, 1 234,5 or 1.234,50."""
    text = re.sub(r"[\s\u00a0\u202f']", "", str(value or "")).translate(str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789."))
    if "," in text and "." in text:
        text = text.replace(".", "").replace(",", ".") if text.rfind(",") > text.rfind(".") else text.replace(",", "")
    else:
        text = text.replace(",", ".")
    if not re.fullmatch(r"[+-]?(\d{1,15}(\.\d{0,9})?|\.\d{1,9})", text):
        return None
    return float(text)


def show_number(value: Any, decimals: int | None = None) -> str:
    if value is None:
        return ""
    amount = float(value)
    if decimals is not None and abs(amount) < 1e12:  # Half goes up, as people expect: 11.25 is 11.3.
        amount = math.copysign(math.floor(abs(amount) * 10 ** decimals + 0.5 + 1e-9) / 10 ** decimals, amount)
    text = f"{amount:,.{decimals}f}" if decimals is not None else f"{amount:,.6f}".rstrip("0").rstrip(".")
    comma = LANGUAGE.split("-")[0].lower() in {"de", "es", "fr", "it", "nl", "pt", "tr", "pl", "ru"}
    text = text.translate(str.maketrans(",.", "\u00a0,")) if comma else text
    return "0" if text in {"-0", ""} else text


def csv_file(name: str, head: list[str], lines: list[list[Any]]) -> "Response":
    """A table that spreadsheets open. A cell that would start a formula there is made harmless."""
    def cell(value: Any) -> str:
        text = "" if value is None else str(value)
        harmless = re.fullmatch(r"[+-]?[\d\s().,-]*", text)
        return "'" + text if text[:1] in "=+-@\t\r" and text and not harmless else text

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([cell(item) for item in head])
    writer.writerows([[cell(item) for item in line] for line in lines])
    return Response("\ufeff" + buffer.getvalue(), type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{re.sub(r"[^a-z0-9-]", "", name) or "list"}.csv"'})


# ---------------------------------------------------------------- pictures

_PICTURES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}


def _picture_kind(body: bytes) -> str:
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if body.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "webp"
    return "gif" if body[:6] in {b"GIF87a", b"GIF89a"} else ""


def save_picture(body: bytes) -> str:
    """Store a picture under a new name. Only real PNG, JPEG, WebP and GIF pictures are taken."""
    kind = _picture_kind(body)
    if not kind or len(body) > MAX_UPLOAD:
        raise Problem(T("picture_wrong"))
    FILES.mkdir(exist_ok=True)
    if sum(item.stat().st_size for item in FILES.iterdir()) + len(body) > MAX_FILES_BYTES:
        raise Problem(T("storage_full"))
    name = f"{secrets.token_hex(12)}.{kind}"
    (FILES / name).write_bytes(body)
    return name


def remove_picture(name: str) -> None:
    if re.fullmatch(r"[a-f0-9]{24}\.(png|jpg|webp|gif)", name or ""):
        (FILES / name).unlink(missing_ok=True)


# ---------------------------------------------------------------- requests and answers

class Problem(Exception):
    """Something the person can correct. The text is shown on the page."""

    def __init__(self, text: str, status: int = 400) -> None:
        super().__init__(text)
        self.text, self.status = text, status


class Response:
    def __init__(self, body: Any = "", status: int = 200, type: str = "text/html; charset=utf-8",
                 headers: dict[str, str] | None = None) -> None:
        self.body = body if isinstance(body, bytes) else str(body).encode("utf-8")
        self.status, self.type, self.headers, self.cookies = status, type, dict(headers or {}), []  # type: ignore[var-annotated]


def go(path: str, done: str = "") -> Response:
    """Send the browser to another page of this app, with a short message there."""
    if done:
        path += ("&" if "?" in path else "?") + urlencode({"done": done})
    return Response("", status=303, headers={"Location": path})


def as_json(value: Any, status: int = 200) -> Response:
    return Response(json.dumps(value, ensure_ascii=False, indent=2), status=status, type="application/json; charset=utf-8")


class Request:
    def __init__(self, method: str, target: str, headers: Any, peer: str) -> None:
        parts = urlsplit(target)
        # Lynewright names the visitor in the last part of this line. Behind a proxy many visitors may share one address.
        peer = (headers.get("X-Forwarded-For") or "").rpartition(",")[2].strip()[:64] or peer
        self.method, self.path, self.headers, self.peer = method, unquote(parts.path) or "/", headers, peer
        self.query = dict(parse_qsl(parts.query, keep_blank_values=True, max_num_fields=60))
        self.form: dict[str, str] = {}
        self.lists: dict[str, list[str]] = {}
        self.files: dict[str, bytes] = {}
        self.body = b""
        self.params: dict[str, str] = {}
        self.cookies = dict(part.strip().split("=", 1) for part in (headers.get("Cookie") or "").split(";") if "=" in part)
        self.session = ""

    @property
    def owner(self) -> bool:
        return bool(self.session)

    def read_form(self, body: bytes) -> None:
        kind = self.headers.get("Content-Type") or ""
        fields: list[tuple[str, str]] = []
        if kind.startswith("application/x-www-form-urlencoded"):
            fields = parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True, max_num_fields=500)
        elif match := re.search(r'multipart/form-data;.*boundary="?([^";]{1,100})"?', kind):
            for part in (b"\r\n" + body).split(b"\r\n--" + match.group(1).encode())[1:]:
                head, found, content = part.partition(b"\r\n\r\n")
                name = re.search(r'\bname="([^"]{1,100})"', head.decode("utf-8", "replace"))
                if not found or not name:
                    continue
                if b"filename=" in head:
                    if content:
                        self.files[name.group(1)] = content
                else:
                    fields.append((name.group(1), content.decode("utf-8", "replace")))
        for name, value in fields:
            text = value.replace("\x00", "").strip()
            self.form[name] = text
            self.lists.setdefault(name, []).append(text)

    def text(self, name: str, limit: int = 200) -> str:
        value = self.form.get(name, "")
        if len(value) > limit:
            raise Problem(T("too_long", limit=limit))
        return value


class Limiter:
    """At most ``count`` tries in ``seconds`` for one key."""

    def __init__(self, count: int, seconds: int) -> None:
        self.count, self.seconds, self.tries, self.lock = count, seconds, {}, threading.Lock()  # type: ignore[var-annotated]

    def full(self, key: str) -> bool:
        with self.lock:
            fresh = [moment for moment in self.tries.get(key, []) if moment > time.monotonic() - self.seconds]
            self.tries[key] = fresh
            return len(fresh) >= self.count

    def add(self, key: str) -> None:
        with self.lock:
            if len(self.tries) > 5000:
                self.tries.clear()
            self.tries.setdefault(key, []).append(time.monotonic())

    def forget(self, key: str) -> None:
        with self.lock:
            self.tries.pop(key, None)


class Pace:
    """``count`` tries at once for one key, then one more every ``seconds``. It slows down, but never locks for long."""

    def __init__(self, count: int, seconds: float) -> None:
        self.count, self.seconds, self.until, self.lock = count, seconds, {}, threading.Lock()  # type: ignore[var-annotated]

    def take(self, key: str = "") -> bool:
        moment = time.monotonic()
        with self.lock:
            if len(self.until) > 5000:
                self.until = {name: until for name, until in self.until.items() if until > moment}
            if len(self.until) > 5000:
                self.until.clear()
            until = max(self.until.get(key, 0.0), moment) + self.seconds
            if until - moment > self.count * self.seconds:
                return False
            self.until[key] = until
            return True


# ---------------------------------------------------------------- the owner

def _hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return f"scrypt:{base64.b64encode(salt).decode()}:{base64.b64encode(key).decode()}"


def _password_fits(password: str, stored: str) -> bool:
    try:
        _name, salt, key = stored.split(":")
        found = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(found, base64.b64decode(key))
    except (ValueError, TypeError):
        return False


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class App:
    """The routes of one program, its private area and the page around every answer."""

    def __init__(self, *, schema: str = "", nav: Callable[["Request"], list[tuple[str, str]]] | None = None) -> None:
        self.routes: list[tuple[str, re.Pattern[str], Callable[..., Any], bool, bool]] = []
        self.nav = nav or (lambda request: [])
        # Passwords are tried slowly, but strangers can never shut the owner out: a browser in which the owner was signed in
        # before has its own count, and for all others a try is free again after a few seconds.
        self.tries, self.all_tries = Pace(8, 5), Pace(30, 2)
        self.sent_forms = Limiter(int((SETTINGS.get("limits") or {}).get("forms_per_minute") or 60), 60)
        self._scrypt = threading.Semaphore(2)       # Each check of a password takes 16 MB and some work.
        with database() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kit_values(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS kit_sessions(id TEXT PRIMARY KEY, until INTEGER NOT NULL);
            """ + schema)
            db.execute("INSERT OR IGNORE INTO kit_values(key,value) VALUES('secret',?)", (json.dumps(secrets.token_hex(32)),))
        self.secret = str(recall("secret"))
        self._reset_password()
        self.get("/health")(lambda request: as_json({"status": "ok", "owner_set": recall("password") is not None}))
        self.get("/style.css")(lambda request: Response(
            colours() + (HERE / "style.css").read_text(encoding="utf-8"), type="text/css; charset=utf-8",
            headers={"Cache-Control": "public, max-age=300"}))
        self.get("/page.js")(lambda request: Response(
            (HERE / "page.js").read_bytes(), type="text/javascript; charset=utf-8", headers={"Cache-Control": "public, max-age=300"}))
        self.get("/files/<name>")(self._file)
        self.get("/sign-in")(self._sign_in_page)
        self.post("/sign-in")(self._sign_in)
        self.post("/sign-out", owner=True)(self._sign_out)
        self.get("/owner/password", owner=True)(self._password_page)
        self.post("/owner/password", owner=True)(self._change_password)

    @staticmethod
    def _reset_password() -> None:
        """A forgotten password: start once with a new word in OWNER_RESET, and choose a new one."""
        word = os.environ.get("OWNER_RESET", "").strip()
        if word and recall("reset") != word:
            with database() as db:
                db.execute("DELETE FROM kit_values WHERE key='password'")
                db.execute("DELETE FROM kit_sessions")
            remember("reset", word)

    def get(self, path: str, *, owner: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self.route("GET", path, owner=owner)

    def post(self, path: str, *, owner: bool = False) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self.route("POST", path, owner=owner)

    def route(self, method: str, path: str, *, owner: bool = False, form: bool = True) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """``form=False`` is for programs: no form token, and the body stays as it was sent."""
        pattern = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]{1,80})", path) + "$")

        def keep(function: Callable[..., Any]) -> Callable[..., Any]:
            self.routes.append((method, pattern, function, owner, form))
            return function
        return keep

    # -- tokens in forms

    def token(self, request: Request) -> str:
        if request.owner:
            return hmac.new(self.secret.encode(), f"owner:{request.session}".encode(), "sha256").hexdigest()
        until = str(now() + FORM_SECONDS)
        return until + "." + hmac.new(self.secret.encode(), f"form:{until}".encode(), "sha256").hexdigest()

    def _token_fits(self, request: Request) -> bool:
        given = request.form.get("form_token") or request.headers.get("X-Form-Token") or ""
        if request.owner:
            return hmac.compare_digest(given.encode(), self.token(request).encode())
        until, _dot, mark = given.partition(".")
        wanted = hmac.new(self.secret.encode(), f"form:{until}".encode(), "sha256").hexdigest()
        return until.isascii() and until.isdigit() and int(until) > now() and hmac.compare_digest(mark.encode(), wanted.encode())

    def form(self, request: Request, action: str, body: Any, *, button: str = "", cls: str = "", upload: bool = False,
             method: str = "post", ask: str = "", button_cls: str = "") -> Html:
        return H('<form method="{}" action="{}" class="{}"{}{}>{}{}{}</form>', method, action, cls or "form",
                 Html(' enctype="multipart/form-data"') if upload else "", H(' data-ask="{}"', ask) if ask else "",
                 H('<input type="hidden" name="form_token" value="{}">', self.token(request)) if method == "post" else "", body,
                 H('<button class="button {}">{}</button>', button_cls, button) if button else "")

    # -- answering

    def answer(self, request: Request, read: Callable[[int], bytes]) -> Response:
        method = "GET" if request.method == "HEAD" else request.method
        found = [(route, match) for route in self.routes if (match := route[1].match(request.path))]
        chosen = next(((route, match) for route, match in found if route[0] == method), None)
        if chosen is None:
            raise Problem(T("not_found"), 405 if found else 404)
        (_method, _pattern, function, owner, form), match = chosen
        request.params = match.groupdict()
        request.session = self._session(request)
        if owner and not request.owner:
            if method == "GET":
                return go("/sign-in?" + urlencode({"next": request.path}))
            raise Problem(T("sign_in_first"), 403)
        if method != "GET":
            body = read(MAX_UPLOAD + MAX_FORM if request.owner else MAX_FORM)
            if form:
                if request.headers.get("Sec-Fetch-Site") not in {None, "same-origin", "none"}:
                    raise Problem(T("form_old"), 403)
                request.read_form(body)
                if not self._token_fits(request):
                    raise Problem(T("form_old"), 403)
                if not request.owner and function != self._sign_in:       # Signing in has its own pace.
                    if self.sent_forms.full(request.peer):
                        raise Problem(T("too_many"), 429)
                    self.sent_forms.add(request.peer)
            else:
                request.body = body
        result = function(request, **request.params)
        return result if isinstance(result, Response) else Response(result)

    def page(self, request: Request, title: str, body: Any, *, wide: bool = False, plain_title: bool = False,
             status: int = 200) -> Response:
        """The whole page: top bar, message, content and foot."""
        name = str(SETTINGS.get("name") or title)
        links = self.nav(request)
        here = request.path
        menu = [H('<a href="{}"{}>{}</a>', path, Html(' aria-current="page"') if path == here else "", label) for path, label in links]
        if request.owner:
            menu.append(self.form(request, "/sign-out", H('<button class="link">{}</button>', T("sign_out")), cls="inline"))
        done = request.query.get("done", "")
        note = H('<p class="note good" role="status">{}</p>', T("done_" + done)) if f"done_{done}" in WORDS["en"] else ""
        foot = [H("<span>{}</span>", SETTINGS["foot"])] if SETTINGS.get("foot") else []
        if not request.owner:
            foot.append(H('<a href="{}">{}</a>', "/owner", T("owner_area")))
        return Response(H(
            '<!doctype html><html lang="{lang}" dir="{dir}"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark">'
            '<title>{full}</title><meta name="description" content="{about}"><link rel="icon" href="{icon}">'
            '<link rel="stylesheet" href="/style.css"><script src="/page.js" defer></script></head><body>'
            '<a class="skip" href="#main">{skip}</a>'
            '<header class="top"><div class="bar"><a class="brand" href="/"><span class="mark" aria-hidden="true">{letter}</span>'
            '<span>{name}</span></a>{menu}</div></header>'
            '<main id="main" class="{width}">{note}{head}{body}</main><footer class="foot"><div class="bar">{foot}</div></footer>'
            '</body></html>',
            lang=LANGUAGE, dir=DIRECTION, full=name if title == name else f"{title} · {name}", about=str(SETTINGS.get("about") or "")[:200],
            icon=self._icon(name), skip=T("skip"), letter=name[:1].upper(), name=name,
            menu=H('<nav aria-label="{}">{}</nav>', T("menu"), menu) if menu else "", width="wide" if wide else "narrow",
            note=note, head="" if plain_title else H("<h1>{}</h1>", title), body=body, foot=foot), status=status)

    @staticmethod
    def _icon(name: str) -> str:
        colour = str(SETTINGS.get("colour") or "")
        colour = colour if re.fullmatch(r"#[0-9a-fA-F]{6}", colour) else "#4f46e5"
        picture = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="16" fill="{colour}"/>'
                   f'<text x="32" y="44" font-family="sans-serif" font-size="34" font-weight="700" text-anchor="middle" fill="#fff">'
                   f'{esc(name[:1].upper())}</text></svg>')
        return "data:image/svg+xml," + quote(picture)

    # -- pages of the kit

    @staticmethod
    def _file(request: Request, name: str) -> Response:
        if not re.fullmatch(r"[a-f0-9]{24}\.(png|jpg|webp|gif)", name) or not (FILES / name).is_file():
            raise Problem(T("not_found"), 404)
        return Response((FILES / name).read_bytes(), type=_PICTURES[name.rsplit(".", 1)[1]],
                        headers={"Cache-Control": "public, max-age=604800, immutable"})

    @staticmethod
    def _session(request: Request) -> str:
        given = request.cookies.get("owner", "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{40,60}", given):
            return ""
        found = one("SELECT 1 FROM kit_sessions WHERE id=? AND until>?", _digest(given), now())
        return given if found else ""

    @staticmethod
    def _next(request: Request) -> str:
        path = request.form.get("next") or request.query.get("next") or "/owner"
        return path if re.fullmatch(r"/[A-Za-z0-9][A-Za-z0-9/_-]*", path) else "/owner"

    def _sign_in_page(self, request: Request, problem: str = "", status: int = 200) -> Response:
        if request.owner:
            return go("/owner")
        first = recall("password") is None
        fields = [H('<input type="hidden" name="next" value="{}">', self._next(request)),
                  password_field("password", T("password_new") if first else T("password"), new=first)]
        if first:
            fields.append(password_field("repeat", T("password_repeat"), new=True))
        body = H('<section class="card small"><h1>{}</h1><p class="soft">{}</p>{}{}</section>',
                 T("setup_title") if first else T("sign_in_title"), T("setup_text") if first else T("sign_in_text"),
                 H('<p class="note bad" role="alert">{}</p>', problem) if problem else "",
                 self.form(request, "/sign-in", fields, button=T("setup_button") if first else T("sign_in")))
        return self.page(request, T("setup_title") if first else T("sign_in_title"), body, plain_title=True, status=status)

    def _sign_in(self, request: Request) -> Response:
        if recall("password") is not None and not self._may_try(request):
            return self._sign_in_page(request, T("wait_password"), 429)
        password = request.form.get("password", "")[:200]
        with self._scrypt:
            stored = recall("password")
            if stored is None:
                if len(password) < MIN_PASSWORD:
                    return self._sign_in_page(request, T("password_short", count=MIN_PASSWORD), 400)
                if password != request.form.get("repeat", "")[:200]:
                    return self._sign_in_page(request, T("password_different"), 400)
                with database() as db:
                    # Two first visits at the same moment: only one of them becomes the owner.
                    if not db.execute("INSERT OR IGNORE INTO kit_values(key,value) VALUES('password',?)",
                                      (json.dumps(_hash_password(password)),)).rowcount:
                        raise Problem(T("form_old"), 409)
            elif not _password_fits(password, stored):
                return self._sign_in_page(request, T("password_wrong"), 403)
        return self._new_session(request, go(self._next(request)))

    def _may_try(self, request: Request) -> bool:
        name, _dot, mark = request.cookies.get("known", "").partition(".")
        if name and hmac.compare_digest(mark.encode(), self._known_mark(name).encode()):
            return self.tries.take("known:" + name)
        return self.tries.take("from:" + request.peer) and self.all_tries.take()

    def _known_mark(self, name: str) -> str:
        return hmac.new(self.secret.encode(), f"known:{name}".encode(), "sha256").hexdigest()

    def _new_session(self, request: Request, response: Response) -> Response:
        token = secrets.token_urlsafe(32)
        with database() as db:
            db.execute("DELETE FROM kit_sessions WHERE until<?", (now(),))
            db.execute("INSERT INTO kit_sessions(id,until) VALUES(?,?)", (_digest(token), now() + SESSION_SECONDS))
        response.cookies.append(f"owner={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={SESSION_SECONDS}")
        # It opens nothing. It only says that somebody who knew the password used this browser, so it stays after signing out.
        name = secrets.token_hex(12)
        response.cookies.append(f"known={name}.{self._known_mark(name)}; Path=/sign-in; HttpOnly; SameSite=Lax; Max-Age={KNOWN_SECONDS}")
        return response

    @staticmethod
    def _sign_out(request: Request) -> Response:
        change("DELETE FROM kit_sessions WHERE id=?", _digest(request.session))
        response = go("/")
        response.cookies.append("owner=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0")
        return response

    def _password_page(self, request: Request, problem: str = "", status: int = 200) -> Response:
        body = H('<section class="card small">{}{}</section>',
                 H('<p class="note bad" role="alert">{}</p>', problem) if problem else "",
                 self.form(request, "/owner/password", [password_field("old", T("password_old")),
                           password_field("password", T("password_new"), new=True), password_field("repeat", T("password_repeat"), new=True)],
                           button=T("save")))
        return self.page(request, T("password_change"), body, status=status)

    def _change_password(self, request: Request) -> Response:
        if not self.tries.take("signed in:" + _digest(request.session)):
            return self._password_page(request, T("wait_password"), 429)
        password = request.form.get("password", "")[:200]
        with self._scrypt:
            if not _password_fits(request.form.get("old", "")[:200], str(recall("password") or "")):
                return self._password_page(request, T("password_wrong"), 403)
            if len(password) < MIN_PASSWORD or password != request.form.get("repeat", "")[:200]:
                return self._password_page(request, T("password_short", count=MIN_PASSWORD) if len(password) < MIN_PASSWORD
                                           else T("password_different"), 400)
            remember("password", _hash_password(password))
        change("DELETE FROM kit_sessions")
        return self._new_session(request, go("/owner", "password"))

    def run(self) -> None:
        serve(self)


# ---------------------------------------------------------------- pieces of pages

def password_field(name: str, label: str, *, new: bool = False) -> Html:
    return H('<label class="field"><span>{}</span><input type="password" name="{}" required maxlength="200" minlength="{}" autocomplete="{}"></label>',
             label, name, MIN_PASSWORD if new else 1, "new-password" if new else "current-password")


def field(name: str, label: str, value: Any = "", *, kind: str = "text", required: bool = False, help: str = "",
          options: list[Any] | None = None, attributes: str = "", rows: int = 4, limit: int = 0) -> Html:
    """One input with its label. ``kind`` is an HTML input type, or textarea, select, checkbox or radio."""
    need = Html(" required") if required else ""
    extra = Html(attributes)
    limit = limit or (4000 if kind == "textarea" else 200)
    mark = H(' <em class="soft">{}</em>', T("optional")) if not required and kind != "checkbox" else ""
    hint = H('<small class="soft">{}</small>', help) if help else ""
    if kind == "checkbox":
        return H('<label class="check"><input type="checkbox" name="{}" value="1"{}{}{}><span>{}</span></label>',
                 name, Html(" checked") if value else "", need, extra, label)
    pairs = [item if isinstance(item, (tuple, list)) else (item, item) for item in options or []]
    if kind == "radio":
        items = [H('<label class="option"><input type="radio" name="{}" value="{}"{}{}><span>{}</span></label>',
                   name, key, Html(" checked") if str(key) == str(value) else "", need, text) for key, text in pairs]
        return H('<fieldset class="field"><legend>{}{}</legend><div class="options">{}</div>{}</fieldset>', label, mark, items, hint)
    if kind == "select":
        items = [H('<option value="{}"{}>{}</option>', key, Html(" selected") if str(key) == str(value) else "", text) for key, text in pairs]
        first = "" if any(str(key) == "" for key, _text in pairs) else H('<option value="">{}</option>', T("choose"))
        return H('<label class="field"><span>{}{}</span><select name="{}"{}{}>{}{}</select>{}</label>', label, mark, name, need, extra, first, items, hint)
    if kind == "textarea":
        return H('<label class="field"><span>{}{}</span><textarea name="{}" rows="{}" maxlength="{}"{}{}>{}</textarea>{}</label>',
                 label, mark, name, rows, limit, need, extra, value, hint)
    return H('<label class="field"><span>{}{}</span><input type="{}" name="{}" value="{}" maxlength="{}"{}{}>{}</label>',
             label, mark, kind, name, value, limit, need, extra, hint)


def empty(title: str, text: str, action: Any = "") -> Html:
    return H('<div class="empty"><svg viewBox="0 0 48 48" aria-hidden="true"><rect x="8" y="10" width="32" height="28" rx="6"/>'
             '<path d="M8 27h9l3 4h8l3-4h9"/></svg><h2>{}</h2><p class="soft">{}</p>{}</div>', title, text, action)


def kept(request: Request, *names: str) -> str:
    """Parts of the address of this page, to give them to the next one."""
    return urlencode({name: request.query[name] for name in names if request.query.get(name)})


def pages(request: Request, count: int, size: int) -> tuple[int, Html]:
    """The offset of the page that was asked for, and the links to the pages next to it."""
    last = max(1, -(-count // size))
    here = min(last, max(1, int(request.query.get("page", "1")) if request.query.get("page", "1").isascii() and request.query.get("page", "1").isdigit() else 1))
    if last == 1:
        return 0, Html("")

    def link(page: int, label: str) -> Html:
        if not 1 <= page <= last:
            return Html("<span></span>")
        return H('<a class="button quiet" href="?{}">{}</a>', urlencode({**request.query, "page": page}), label)
    return (here - 1) * size, H('<nav class="pages" aria-label="{}">{}<span class="soft">{}</span>{}</nav>', T("pages"),
                                link(here - 1, T("back")), T("page_of", page=here, last=last), link(here + 1, T("next")))


# ---------------------------------------------------------------- the server

_SAFE = {
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; connect-src 'self'; "
                               "form-action 'self'; base-uri 'none'; frame-ancestors 'self'",
}


def _handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version, server_version, sys_version, timeout = "HTTP/1.1", "app", "", 20

        def _work(self) -> None:
            self.close_connection = True
            try:
                request = Request(self.command, self.path, self.headers, self.client_address[0])
            except ValueError:
                return self._send(Response("Bad request", 400, "text/plain; charset=utf-8"))
            programs = request.path.startswith("/api/") or "application/json" in (self.headers.get("Accept") or "")
            try:
                response = app.answer(request, self._read)
            except Problem as problem:
                response = as_json({"error": problem.text}, problem.status) if programs else self._problem(request, problem)
            except (ConnectionError, TimeoutError):
                return
            except Exception:
                traceback.print_exc()
                problem = Problem(T("broken"), 500)
                response = as_json({"error": problem.text}, 500) if programs else self._problem(request, problem)
            self._send(response)

        def _problem(self, request: Request, problem: Problem) -> Response:
            back = request.path if request.method == "GET" else (request.headers.get("Referer") or "")
            path = urlsplit(back).path if problem.status not in {404, 405} else "/"
            body = H('<section class="card small center"><h1>{}</h1><p>{}</p><p><a class="button" href="{}">{}</a></p></section>',
                     T("sorry"), problem.text, path if re.match(r"^/(?!/)", path or "") and request.method != "GET" else "/", T("back"))
            return app.page(request, T("sorry"), body, plain_title=True, status=problem.status)

        def _read(self, limit: int) -> bytes:
            length = self.headers.get("Content-Length") or "0"
            if self.headers.get("Transfer-Encoding") or not length.isascii() or not length.isdigit():
                raise Problem(T("form_old"), 411)
            if int(length) > limit:
                raise Problem(T("too_large"), 413)
            return self.rfile.read(int(length))

        def _send(self, response: Response) -> None:
            secure = "; Secure" if (self.headers.get("X-Forwarded-Proto") or "").lower() == "https" else ""
            headers = {"Cache-Control": "no-store", **_SAFE, **response.headers}
            try:
                self.send_response(response.status)
                self.send_header("Content-Type", response.type)
                self.send_header("Content-Length", str(len(response.body)))
                self.send_header("Connection", "close")
                for name, value in headers.items():
                    self.send_header(name, value)
                for cookie in response.cookies:
                    self.send_header("Set-Cookie", cookie + secure)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(response.body)
            except (ConnectionError, TimeoutError):
                pass

        do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _work

        def log_message(self, format: str, *args: Any) -> None:
            # Only the path: what people search for or type is not written to the log.
            print(f"{self.command or '-'} {urlsplit(self.path).path[:200] if getattr(self, 'path', '') else '-'} {args[1] if len(args) > 1 else ''}", flush=True)

    return Handler


class _Server(ThreadingHTTPServer):
    daemon_threads, request_queue_size, _free = True, 64, threading.BoundedSemaphore(64)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._free.acquire(timeout=5):
            return self.shutdown_request(request)
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._free.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._free.release()

    def handle_error(self, request: Any, client_address: Any) -> None:
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            traceback.print_exc()


def serve(app: App) -> None:
    address = (os.environ.get("HOST", "0.0.0.0"), int(os.environ.get("PORT", "8080")))
    server = _Server(address, _handler(app))
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown, daemon=True).start())
    print(f"Ready on port {server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
