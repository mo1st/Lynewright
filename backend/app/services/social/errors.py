"""Provider-neutral errors for social publishing."""
from __future__ import annotations

import re


_RETRYABLE = {"rate_limited", "transient"}
_FALLBACK_PATTERNS = (
    (re.compile(r"\bEAA[A-Za-z0-9_-]{1,}"), "[REDACTED:meta token]"),
    (re.compile(r"\bya29\.[A-Za-z0-9._~+/-]{3,}"), "[REDACTED:google token]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{8,}=?"), "[REDACTED:bearer]"),
)


def _redact(message: str) -> str:
    # Shared redaction first, then the provider-token patterns as a second
    # layer: the shared Meta pattern only matches full-length tokens, and a
    # truncated token in a provider error message must still be hidden.
    try:
        from app.services.vps_access.redaction import redact_text
    except ImportError:
        pass
    else:
        message = redact_text(message)[0]
    for pattern, replacement in _FALLBACK_PATTERNS:
        message = pattern.sub(replacement, message)
    return message


class SocialError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool | None = None,
        provider: str = "",
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.retryable = self.code in _RETRYABLE if retryable is None else bool(retryable)
        self.provider = str(provider or "")
        self.retry_after = retry_after

    def to_safe_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "message": _redact(str(self)),
            "provider": self.provider,
            "retry_after": self.retry_after,
        }
