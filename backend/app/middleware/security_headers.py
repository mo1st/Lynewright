"""Response hardening headers.

Scope is deliberate. Two headers are safe on every response and are set
unconditionally; framing rules and a content policy are set only on the
responses that are actually *documents* (HTML and SVG), because this origin
mostly serves other things:

- the JSON API, where a content policy is inert;
- file downloads such as media and build artifacts.

A route that has already set one of these headers keeps its own value.
"""
from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app.config import get_settings

# Two years, the minimum for preload eligibility. Production-only: sent from a
# development server it would pin the browser to HTTPS for localhost and break
# every later plain-HTTP run, and browsers ignore it over HTTP anyway.
_HSTS = "max-age=63072000; includeSubDomains"

# An HTML response needs at most an inline <style> block and no script, so the
# policy can deny script outright rather than negotiate with it. `data:` images
# are allowed so that a page may inline artwork.
_HTML_CSP = (
    "default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)

# An SVG fetched as a top-level document is a script execution context, which
# is the whole reason this one is locked to nothing but inline styles.
_SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'"

_DOCUMENT_POLICIES = {
    "text/html": _HTML_CSP,
    "image/svg+xml": _SVG_CSP,
}


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        headers = response.headers
        # setdefault throughout: a route that has already made a deliberate
        # choice (a route may set its own nosniff) keeps it.
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if get_settings().is_production:
            headers.setdefault("Strict-Transport-Security", _HSTS)

        media_type = headers.get("content-type", "").split(";")[0].strip().lower()
        policy = _DOCUMENT_POLICIES.get(media_type)
        if policy is not None:
            headers.setdefault("Content-Security-Policy", policy)
            # frame-ancestors covers modern browsers; this covers the rest.
            headers.setdefault("X-Frame-Options", "DENY")
        return response
