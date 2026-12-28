"""Keep bearer media credentials out of logs.

The path segment after ``/api/media/u/`` (upload grant) and ``/api/media/l/``
(download link) *is* the credential. Everything that logs or stores a request
path, URL or free text that may embed one routes it through here.
"""
from __future__ import annotations

import logging
import re

REDACTED = "<redacted>"

# Segment ends at "/", "?", "#", whitespace, a quote, or angle bracket (which
# also makes the substitution idempotent). A segment that is already a
# ``sha256-<hex>`` digest (see request_logging._safe_log_path) is kept: it is
# the non-reversible correlation id, not the credential.
_STOP = "/?#" + r"\s" + "\"'<>" + "\\\\"  # / ? # whitespace " ' < > backslash
_MEDIA_TOKEN = re.compile(
    "(/api/media/[ul]/)"
    "(?!sha256-[0-9a-f]{64}(?:[" + _STOP + "]|$))"
    "[^" + _STOP + "]+"
)


def redact_media_tokens(text: str) -> str:
    """Replace media bearer tokens in ``text`` with ``<redacted>``.

    Query strings and every other part of the text are left intact.
    """
    if not text or "/api/media/" not in text:
        return text
    return _MEDIA_TOKEN.sub(lambda match: match.group(1) + REDACTED, text)


class UvicornAccessRedactionFilter(logging.Filter):
    """Rewrite uvicorn access records so they never carry a media token."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(
                    redact_media_tokens(item) if isinstance(item, str) else item
                    for item in record.args
                )
            elif isinstance(record.args, dict):
                record.args = {
                    key: redact_media_tokens(item) if isinstance(item, str) else item
                    for key, item in record.args.items()
                }
            if isinstance(record.msg, str):
                record.msg = redact_media_tokens(record.msg)
        except Exception:
            # Fail closed: never let an unredactable record through.
            return False
        return True


def install_access_log_redaction() -> None:
    """Attach the filter to ``uvicorn.access`` (idempotent)."""
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(item, UvicornAccessRedactionFilter) for item in logger.filters):
        logger.addFilter(UvicornAccessRedactionFilter())
