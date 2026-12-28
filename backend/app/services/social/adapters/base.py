"""Provider-neutral contracts shared by direct social publishing adapters."""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from json import dumps as _json_dumps
from typing import TYPE_CHECKING, Any, Protocol, BinaryIO
from urllib.parse import urlencode, urlsplit, urlunsplit

from app.config import get_settings

if TYPE_CHECKING:
    from app.services.social.accounts import SocialAccount
    from app.services.social.content_package import ContentPackage
    from app.services.social.ledger import LedgerEntry
    from app.services.social.media_delivery import MediaDelivery


class HttpClient(Protocol):
    def request(self, method: str, url: str, *, headers: dict | None = None, params: dict | None = None,
                json: dict | None = None, data: bytes | BinaryIO | None = None,
                timeout: float = 60.0) -> "HttpResponse": ...


@dataclass
class HttpResponse:
    status: int
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


@dataclass
class StepResult:
    state: str
    remote_upload_id: str | None = None
    remote_post_id: str | None = None
    verified: bool = False
    detail: dict = field(default_factory=dict)


class PublisherAdapter(Protocol):
    provider: str

    def health(self, account: SocialAccount) -> dict: ...
    def start(self, entry: LedgerEntry, pkg: ContentPackage, account: SocialAccount, media: MediaDelivery) -> StepResult: ...
    def advance(self, entry: LedgerEntry, account: SocialAccount) -> StepResult: ...
    def reconcile(self, entry: LedgerEntry, account: SocialAccount, pkg: ContentPackage) -> StepResult: ...
    def quotas(self, account: SocialAccount) -> dict: ...


_STREAM_CHUNK_SIZE = 1024 * 1024
# 308 is missing on purpose: YouTube answers it, without a new address, while an upload is unfinished.
_REDIRECTS = frozenset({301, 302, 303, 307})


class RedirectRefused(OSError):
    """A platform pointed to another address. Following it could hand the access token to somebody else."""


class ResponseTooLarge(OSError):
    pass


class _KeepRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_KeepRedirects)


def _open(request: urllib.request.Request, *, timeout: float) -> Any:
    return _OPENER.open(request, timeout=timeout)


class UrllibHttpClient:
    """HTTPS requests to social platforms. Redirects are refused and answers have a size limit.

    No platform interface used here needs a redirect. Both refusals are raised
    like a lost connection, so callers treat the outcome of the call as unknown.
    """

    def request(self, method: str, url: str, *, headers: dict | None = None, params: dict | None = None,
                json: dict | None = None, data: bytes | BinaryIO | None = None,
                timeout: float = 60.0) -> HttpResponse:
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() != "https" or not parsed.hostname:
                raise ValueError
        except ValueError:
            raise ValueError("HTTPS URL required") from None

        if params:
            query = urlencode(params, doseq=True)
            parsed = parsed._replace(query=f"{parsed.query}&{query}" if parsed.query else query)
            url = urlunsplit(parsed)

        request_headers = dict(headers or {})
        if json is not None:
            if data is not None:
                raise ValueError("provide either json or data")
            data = _json_dumps(json).encode("utf-8")
            if not any(key.lower() == "content-type" for key in request_headers):
                request_headers["Content-Type"] = "application/json"
        if data is not None and not isinstance(data, bytes):
            if not callable(getattr(data, "read", None)):
                raise TypeError("request data must be bytes or a binary stream")
            data = _stream_chunks(data)

        request = urllib.request.Request(url, data=data, headers=request_headers, method=method)
        try:
            response = _open(request, timeout=timeout)
        except urllib.error.HTTPError as response:
            return _http_response(response)
        return _http_response(response)


def _stream_chunks(stream: BinaryIO):
    while True:
        block = stream.read(_STREAM_CHUNK_SIZE)
        if not block:
            return
        if not isinstance(block, bytes):
            raise TypeError("request body stream must return bytes")
        for start in range(0, len(block), _STREAM_CHUNK_SIZE):
            yield block[start:start + _STREAM_CHUNK_SIZE]


def _http_response(response: Any) -> HttpResponse:
    try:
        status = getattr(response, "status", None)
        if status is None:
            status = response.getcode()
        if int(status) in _REDIRECTS:
            raise RedirectRefused("The platform answered with a redirect, which is not followed.")
        headers = getattr(response, "headers", None)
        limit = get_settings().social_response_max_bytes
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ResponseTooLarge("The platform sent a larger answer than allowed.")
        if getattr(response, "length", None):
            # A read with a size does not notice by itself that the connection broke off early.
            raise http.client.IncompleteRead(body, response.length)
        return HttpResponse(int(status), dict(headers.items()) if headers else {}, body)
    finally:
        close = getattr(response, "close", None)
        if callable(close):
            close()
