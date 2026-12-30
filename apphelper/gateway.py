# SPDX-License-Identifier: AGPL-3.0-or-later
"""Opens apps in the browser, each under its own name: http://<slug>.localhost:8090.

A private app needs a ticket from the dashboard. The server checks it once; then a cookie, only for this
name and not readable by pages, keeps the browser signed in. Requests, long answers and WebSockets are
passed on as they come. The cookie of the helper never reaches the app.
"""
from __future__ import annotations

import html
import ipaddress
import re
import secrets
import socket
import threading
import time
import traceback
from typing import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from .config import Settings
from .door import Limit, connect
from .journal import Journal

TICKET = "lynewright_ticket"
COOKIE = "lynewright_app_session"
MAX_HEAD = 65_536
CHUNK = 65_536
PUBLIC_SECONDS = 30
HEAD_SECONDS = 20
ANSWER_SECONDS = 3600  # An app may think for long, or take a large upload first, but not for good.
MAX_NOTES = 10  # Such as "100 Continue" before an answer.
_SLUG = re.compile(r"[a-z][a-z0-9-]{1,38}[a-z0-9]")
_METHOD = re.compile(r"[A-Z]{3,10}")
_DROP = {"connection", "keep-alive", "proxy-connection", "proxy-authorization", "te", "forwarded", "x-forwarded-for", "x-forwarded-host",
         "x-forwarded-proto", "x-real-ip"}


class BadRequest(Exception):
    pass


def read_head(connection: socket.socket, seconds: float = 0, data: bytes = b"") -> tuple[bytes, bytes]:
    """The head of a message, and what already came after it. ``seconds`` is the limit for the whole head, ``data`` its beginning."""
    until = time.monotonic() + seconds
    while b"\r\n\r\n" not in data:
        if seconds:
            if (left := until - time.monotonic()) <= 0:
                raise TimeoutError
            connection.settimeout(left)
        chunk = connection.recv(CHUNK)
        if not chunk:
            raise EOFError
        data += chunk
        if len(data) > MAX_HEAD and b"\r\n\r\n" not in data[:MAX_HEAD + 4]:
            raise BadRequest("The request has too many or too long headers.")
    head, _, rest = data.partition(b"\r\n\r\n")
    return head, rest


def parse_headers(lines: list[str]) -> list[tuple[str, str]]:
    result = []
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or "\n" in value or "\r" in value or "\x00" in value:
            raise BadRequest("The request has a wrong header.")
        result.append((name, value.strip()))
    return result


def slug_of(host: str, base: str) -> str:
    """The app that a host name means, or an empty text."""
    name = host.lower().rsplit(":", 1)[0] if re.search(r":\d+$", host) else host.lower()
    name = name.rstrip(".")
    slug = name.removesuffix("." + base) if name.endswith("." + base) else ""
    return slug if _SLUG.fullmatch(slug) else ""


def cookie_name(scheme: str) -> str:
    """With https a browser takes a name with this beginning only from the very same address, so another app cannot set it."""
    return "__Host-" + COOKIE if scheme == "https" else COOKIE


def own_cookie(headers: list[tuple[str, str]], scheme: str = "http") -> tuple[list[str], list[tuple[str, str]]]:
    """Our sessions, and the headers without them. Another app under the same domain may have added a wrong one, so every value counts."""
    sessions, kept = [], []
    for name, value in headers:
        if name.lower() != "cookie":
            kept.append((name, value))
            continue
        parts = []
        for part in value.split(";"):
            key, _, text = part.strip().partition("=")
            if key == cookie_name(scheme):
                sessions.append(text)
            elif part.strip() and COOKIE not in key.lower():
                parts.append(part.strip())
        if parts:
            kept.append((name, "; ".join(parts)))
    return list(dict.fromkeys(sessions)), kept


def safe_set_cookie(value: str) -> str | None:
    """An app sets cookies only for its own name, and never ours."""
    parts = [part.strip() for part in value.split(";")]
    name, _, text = parts[0].partition("=")
    if COOKIE in name.lower() or not name.strip() and COOKIE in text.lower():  # Without a name the browser sends the text alone.
        return None
    return "; ".join(part for part in parts if part.partition("=")[0].strip().lower() != "domain")


def from_elsewhere(method: str, headers: list[tuple[str, str]], host: str) -> bool:
    """Whether another website, or another app, uses the browser of a person who is signed in here."""
    values = {name.lower(): value for name, value in headers}
    if "origin" in values and urlsplit(values["origin"]).netloc.lower() != host.lower():
        return True
    follows_link = method in {"GET", "HEAD"} and values.get("sec-fetch-mode") == "navigate" and values.get("sec-fetch-dest") == "document"
    return values.get("sec-fetch-site") in {"same-site", "cross-site"} and not follows_link


def shared_by_one(address: str) -> str:
    """What counts as one address: with IPv6 every home has a whole network. Empty for this computer itself, where a web server
    may stand in front of everybody."""
    try:
        found: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return ""
    if isinstance(found, ipaddress.IPv6Address):
        found = found.ipv4_mapped or found
    if found.is_loopback:
        return ""
    return str(found) if found.version == 4 else str(ipaddress.ip_network((found, 64), strict=False))


class Gateway:
    """``door`` gives the socket of a running app by its slug, ``check`` asks the server about a ticket: whether, how long, for whom."""

    def __init__(self, settings: Settings, journal: Journal, door: Callable[[str], tuple[str, str]], check: Callable[[str, str], tuple[bool, int, str | None]]):
        self.settings, self.journal, self.door, self.check = settings, journal, door, check
        self.public: dict[str, tuple[bool, float]] = {}
        self.slots = threading.BoundedSemaphore(512)
        self.lock = threading.Lock()
        self.addresses: dict[str, int] = {}  # How many connections each address has.
        self.live: dict[socket.socket, tuple[str, str]] = {}  # Open connections to apps: the app and the session.
        self.head_seconds: float = HEAD_SECONDS
        self.answer_seconds: float = ANSWER_SECONDS
        self.server: socket.socket | None = None

    # --- listening

    def listen(self) -> int:
        family = socket.AF_INET6 if ":" in self.settings.open_bind else socket.AF_INET
        server = socket.socket(family, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            server.bind((self.settings.open_bind, self.settings.open_port))
            server.listen(256)
        except OSError:
            server.close()
            raise
        self.server = server
        return server.getsockname()[1]

    def loop(self, stopping: threading.Event) -> None:
        assert self.server is not None
        self.server.settimeout(1)
        while not stopping.is_set():
            try:
                connection, address = self.server.accept()
            except TimeoutError:
                continue
            except OSError:
                if stopping.is_set():
                    break
                time.sleep(0.2)
                continue
            if not self._come(address[0]):
                connection.close()
                continue
            threading.Thread(target=self._serve, args=(connection, address[0]), daemon=True, name="open").start()
        self.server.close()

    def _come(self, address: str) -> bool:
        """Takes a place for a connection, when there is one."""
        if not self.slots.acquire(blocking=False):
            return False
        one, limit = shared_by_one(address), self.settings.open_per_address
        with self.lock:
            if one and limit and self.addresses.get(one, 0) >= limit:
                self.slots.release()
                return False
            if one:
                self.addresses[one] = self.addresses.get(one, 0) + 1
        return True

    def _leave(self, address: str) -> None:
        one = shared_by_one(address)
        with self.lock:
            if one and self.addresses.get(one, 0) > 1:
                self.addresses[one] -= 1
            else:
                self.addresses.pop(one, None)
        self.slots.release()

    def _serve(self, browser: socket.socket, address: str) -> None:
        try:
            browser.settimeout(60)
            try:
                self.handle(browser, address)
            except BadRequest as exc:
                self.page(browser, 400, "This request is not understood", str(exc))
        except (EOFError, OSError):
            pass
        except Exception:  # noqa: BLE001 - one visitor must never stop the others
            traceback.print_exc()
        finally:
            browser.close()
            self._leave(address)

    # --- one request

    def handle(self, browser: socket.socket, address: str) -> None:
        head, rest = read_head(browser, self.head_seconds)
        browser.settimeout(60)
        lines = head.decode("latin-1").split("\r\n")
        words = lines[0].split(" ")
        if len(words) != 3 or not _METHOD.fullmatch(words[0]) or words[2] not in {"HTTP/1.1", "HTTP/1.0"} or not words[1].startswith("/"):
            raise BadRequest("Only ordinary web requests are possible.")
        method, target = words[0], words[1]
        headers = parse_headers(lines[1:])
        hosts = [value for name, value in headers if name.lower() == "host"]
        slug = slug_of(hosts[0], self.settings.open_base) if len(hosts) == 1 else ""
        if not slug:
            return self.page(browser, 404, "There is no app here", f"An app opens under its own name, for example my-app.{self.settings.open_base}.")
        parts = urlsplit(target)
        query = parse_qsl(parts.query, keep_blank_values=True)
        ticket = next((value for name, value in query if name == TICKET), "")
        if ticket:
            return self._sign_in(browser, slug, ticket, parts.path + ("?" + urlencode(kept) if (kept := [item for item in query if item[0] != TICKET]) else ""))
        sessions, headers = own_cookie(headers, self.settings.open_scheme)
        session = next((item for item in sessions if self.journal.session(item, slug)), "")
        known = bool(session)
        if known and from_elsewhere(method, headers, hosts[0]) and not self._is_public(slug):
            return self.page(browser, 403, "This request came from another page", "A private app only answers its own pages.")
        if not known and not self._is_public(slug):
            return self.page(browser, 401, "Please open this app from the dashboard",
                             "This app is private. Go to Apps in your Lynewright dashboard and choose Open. A page that was open before may need this again after a while.")
        with self.lock:
            self.live[browser] = (slug, session)
        try:
            self._pass(browser, address, slug, hosts[0], method, target, headers, rest)
        finally:
            with self.lock:
                self.live.pop(browser, None)

    def _sign_in(self, browser: socket.socket, slug: str, ticket: str, back: str) -> None:
        if len(ticket) > 512:
            raise BadRequest("The ticket is not valid.")
        try:
            allowed, seconds, person = self.check(slug, ticket) if self.journal.by_slug(slug) else (False, 0, "")
        except RuntimeError:
            return self.page(browser, 503, "Lynewright cannot be reached", "The app helper could not ask Lynewright about your ticket. Try again in a moment.")
        if not allowed:
            return self.page(browser, 403, "This link is not valid any more", "Go to Apps in your Lynewright dashboard and choose Open again.")
        # "//other.example" would be another site for the browser.
        back = "/" + back.lstrip("/\\")
        headers = [("Location", back), ("Referrer-Policy", "no-referrer"), ("Cache-Control", "no-store")]
        if person != "":  # Otherwise the app is open for everybody. A session would only stay when that ends.
            token, seconds = secrets.token_urlsafe(32), max(60, seconds or 3600)
            self.journal.add_session(token, slug, time.time() + seconds, person or "")
            secure = "; Secure" if self.settings.open_scheme == "https" else ""
            headers.append(("Set-Cookie", f"{cookie_name(self.settings.open_scheme)}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={seconds}{secure}"))
        self._write(browser, "303 See Other", headers, b"")

    def _is_public(self, slug: str) -> bool:
        """An empty ticket is only allowed for a public app. The answer is kept for a short time. For a name that is not here nobody is asked."""
        if self.journal.by_slug(slug) is None:
            return False
        known = self.public.get(slug)
        if known and known[1] > time.monotonic():
            return known[0]
        try:
            allowed = self.check(slug, "")[0]
        except RuntimeError:
            return bool(known and known[0])  # A public app stays open while the server is away.
        self.public[slug] = (allowed, time.monotonic() + PUBLIC_SECONDS)
        return allowed

    def set_mode(self, app_id: str, slug: str, mode: str) -> None:
        """Who may open the app, as the server says it. Everybody signs in again when that changed."""
        before = self.journal.fact("open:" + app_id)
        if mode == "closed" or before and before != mode:
            self.journal.drop_sessions(slug)
        elif not before and mode != "public":  # The app may have been public before; then it is not known whose they are.
            self.journal.drop_sessions(slug, nameless=True)
        if before != mode:
            self.journal.set_fact("open:" + app_id, mode)
            self.public.pop(slug, None)

    def look_again(self) -> None:
        """Ends connections, such as open WebSockets, that nobody has a right to any more."""
        with self.lock:
            live = list(self.live.items())
        for browser, (slug, session) in live:
            if session and self.journal.session(session, slug) or self._is_public(slug):
                continue
            try:
                browser.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _pass(self, browser: socket.socket, address: str, slug: str, host: str, method: str, target: str,
              headers: list[tuple[str, str]], rest: bytes) -> None:
        door, problem = self.door(slug)
        if not door:
            return self.page(browser, 503, "The app is not running", problem or "Start it in the dashboard under Apps.")
        lengths = [value for name, value in headers if name.lower() == "content-length"]
        coded = [value.lower() for name, value in headers if name.lower() == "transfer-encoding"]
        if len(lengths) > 1 or lengths and (coded or not lengths[0].isdigit()) or coded and coded != ["chunked"]:
            raise BadRequest("The length of the request is not clear.")
        upgrade = next((value for name, value in headers if name.lower() == "upgrade"), "")
        socket_wanted = upgrade.lower() == "websocket" and method == "GET"
        kept = [(name, value) for name, value in headers if name.lower() not in _DROP and not (name.lower() == "upgrade" and not socket_wanted)]
        kept += [("X-Forwarded-For", address), ("X-Forwarded-Host", host), ("X-Forwarded-Proto", self.settings.open_scheme),
                 ("Connection", "Upgrade" if socket_wanted else "close")]
        try:
            app = connect(door, 15)
        except OSError:
            return self.page(browser, 503, "The app does not answer", "It may still be starting. Try again in a moment.")
        with app:
            app.settimeout(None)
            app.sendall("\r\n".join([f"{method} {target} HTTP/1.1", *(f"{name}: {value}" for name, value in kept), "", ""]).encode("latin-1"))
            browser.settimeout(None)
            up = threading.Thread(target=self._up, args=(browser, app, rest, int(lengths[0]) if lengths else None, bool(coded), socket_wanted), daemon=True)
            up.start()
            self._down(browser, app)
            for side in (browser, app):
                try:
                    side.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
            up.join(5)

    @staticmethod
    def _up(browser: socket.socket, app: socket.socket, rest: bytes, length: int | None, chunked: bool, raw: bool) -> None:
        """The body of the request, and not one byte more. For a WebSocket everything."""
        try:
            if raw or chunked:
                # A chunked body carries its own end; the app sees the connection close with the browser.
                if rest:
                    app.sendall(rest)
                while data := browser.recv(CHUNK):
                    app.sendall(data)
                app.shutdown(socket.SHUT_WR)
                return
            left = length or 0
            while left > 0:
                data = rest or browser.recv(min(CHUNK, left))
                rest = b""
                if not data:
                    app.shutdown(socket.SHUT_WR)
                    return
                app.sendall(data[:left])
                left -= len(data)
            # Notice when the browser goes away, so a long answer does not run for nobody.
            if not browser.recv(1):
                app.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _down(self, browser: socket.socket, app: socket.socket) -> None:
        try:
            with Limit(self.answer_seconds) as limit:  # The socket keeps no limit, because the body of the request still goes through it.
                limit.hold(app)
                head, rest = read_head(app)
                notes = 0
                while re.match(rb"HTTP/1\.[01] 1(?!01)\d\d ?", head):  # Only a note before the answer, whose headers count too.
                    notes += 1
                    if notes > MAX_NOTES:
                        raise BadRequest
                    if head.startswith(b"HTTP/1.1 100"):
                        browser.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
                    head, rest = read_head(app, data=rest)
            if re.search(rb"(?<!\r)\n|\r(?!\n)|\x00", head):  # A browser would find other lines here than we do.
                raise BadRequest
        except (EOFError, OSError, BadRequest):
            return self.page(browser, 502, "The app gave no answer", "Its log in the dashboard may show why.")
        lines = head.decode("latin-1").split("\r\n")
        kept = [lines[0]]
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name.lower() == "set-cookie":
                cookie = safe_set_cookie(value.strip())
                if cookie:
                    kept.append(f"Set-Cookie: {cookie}")
            elif name.lower() not in {"keep-alive", "proxy-connection"} and not (name.lower() == "connection" and "101" not in lines[0]):
                kept.append(line)
        if " 101" not in lines[0][:13]:
            kept.append("Connection: close")
        try:
            browser.sendall("\r\n".join([*kept, "", ""]).encode("latin-1") + rest)
            while data := app.recv(CHUNK):
                browser.sendall(data)
        except OSError:
            pass

    # --- own pages

    @staticmethod
    def _write(browser: socket.socket, status: str, headers: list[tuple[str, str]], body: bytes) -> None:
        text = "\r\n".join([f"HTTP/1.1 {status}", *(f"{name}: {value}" for name, value in headers), f"Content-Length: {len(body)}", "Connection: close", "", ""])
        try:
            browser.sendall(text.encode("latin-1", "replace") + body)
        except OSError:
            pass

    def page(self, browser: socket.socket, status: int, title: str, text: str) -> None:
        reason = {400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found", 502: "Bad Gateway", 503: "Service Unavailable"}[status]
        body = (f"<!doctype html><html lang=\"en\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width\"><title>{html.escape(title)}</title>"
                "<style>body{font:16px/1.5 system-ui,sans-serif;max-width:34rem;margin:15vh auto;padding:0 1rem;color-scheme:light dark}h1{font-size:1.4rem}</style>"
                f"<h1>{html.escape(title)}</h1><p>{html.escape(text)}</p></html>").encode()
        self._write(browser, f"{status} {reason}", [("Content-Type", "text/html; charset=utf-8"), ("Cache-Control", "no-store"),
                                                   ("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'"),
                                                   ("X-Content-Type-Options", "nosniff")], body)
