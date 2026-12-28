from __future__ import annotations

import re


_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(
        r"-----BEGIN ([A-Z0-9 ]*PRIVATE KEY)-----[\s\S]*?-----END \1-----"
    )),
    ("bearer", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{6,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\b")),
    ("aws", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[A-Za-z0-9_-]{20,}\b")),
    ("meta_token", re.compile(r"\bEAA[A-Za-z0-9]{20,}\b")),
    ("oauth", re.compile(r"\bya29\.[A-Za-z0-9._-]{10,}\b")),
    ("url", re.compile(r"(?i)([?&](?:sig|signature|token|x-amz-signature)=)([^&#\s\"']+)")),
    ("media_link", re.compile(r"(?i)(/api/media/l/)[A-Za-z0-9_-]{40,}")),
)
_KEY_VALUE = re.compile(
    r"(?i)(?<![A-Z0-9_.-])([A-Z0-9_.-]*(?:secret|token|password|api[_-]?key|client[_-]?secret)[A-Z0-9_.-]*\s*[:=]\s*)"
    r"(?!\[REDACTED:)(\"[^\"\r\n]*\"|'[^'\r\n]*'|[^\s,;}\]]+)"
)


def redact_text(text: str) -> tuple[str, int]:
    """Replace common credentials and signed-link tokens with typed markers."""
    result = str(text)
    count = 0
    for kind, pattern in _PATTERNS:
        def replace(match: re.Match[str], *, selected_kind: str = kind) -> str:
            nonlocal count
            count += 1
            if selected_kind in {"url", "media_link"}:
                return f"{match.group(1)}[REDACTED:{selected_kind}]"
            return f"[REDACTED:{selected_kind}]"

        result = pattern.sub(replace, result)

    def replace_named(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        value = match.group(2)
        if len(value) >= 2 and value[0] in {"'", '"'} and value[-1] == value[0]:
            marker = value[0] + "[REDACTED:key]" + value[0]
        else:
            marker = "[REDACTED:key]"
        return match.group(1) + marker

    result = _KEY_VALUE.sub(replace_named, result)
    return result, count
