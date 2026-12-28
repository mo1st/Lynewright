"""Bounded, redacted executor diagnostic evidence."""
from __future__ import annotations

import json
import re
from typing import Any


MAX_DIAGNOSTICS_CHARS = 8192
MAX_TAIL_BYTES = 8000
_CATEGORIES = {
    "succeeded", "nonzero_exit", "signal", "timeout", "oom", "cancelled",
    "admission_rejected", "input_rejected", "export_rejected", "sandbox_error",
    "indeterminate",
}
_LOG_CAPTURE = {"captured", "unavailable_in_image", "disabled", "failed"}
_PEM_BLOCK = re.compile(r"-----BEGIN [A-Z0-9 ]+-----.*?-----END [A-Z0-9 ]+-----", re.DOTALL)
_URL_QUERY = re.compile(r"(?i)([a-z][a-z0-9+.-]*://[^\s?#]+)\?[^\s#]*")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:[A-Za-z0-9_-]+_)?"
    r"(?:key|token|secret|password|authorization|cookie)\b\s*[:=]\s*"
    r"(?:\"[^\"]*\"|'[^']*'|[^\s,;&]+)"
)
_EXAMPLESECRET = re.compile(r"(?i)EXAMPLESECRET_[A-Z0-9_-]+")
_SK_KEY = re.compile(r"(?i)(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{8,}")
_EMAIL = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")
_LONG_RUN = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9_+/=-]{32,}(?![A-Za-z0-9_-])")


def redact_diagnostic_text(text: str) -> str:
    """Remove common credentials and personal data from task output."""
    text = _PEM_BLOCK.sub("[redacted]", text)
    text = _URL_QUERY.sub(r"\1?[redacted]", text)
    for pattern in (_BEARER, _ASSIGNMENT, _EXAMPLESECRET, _SK_KEY, _EMAIL, _LONG_RUN):
        text = pattern.sub("[redacted]", text)
    return text


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))


def build_diagnostics(
    *,
    category: str,
    exit_code: int | None,
    signal: int | None,
    oom_killed: bool,
    timed_out: bool,
    stdout_tail: bytes,
    stderr_tail: bytes,
    log_capture: str,
    image_digest: str,
    job_id: str,
    tail_bytes_limit: int = 3000,
) -> str:
    """Build the canonical diagnostics payload, bounded for both JSON and journal storage."""
    if category not in _CATEGORIES:
        raise ValueError("Executor diagnostic category is invalid.")
    if log_capture not in _LOG_CAPTURE:
        raise ValueError("Executor log capture state is invalid.")
    if not isinstance(tail_bytes_limit, int) or not 0 <= tail_bytes_limit <= MAX_TAIL_BYTES:
        raise ValueError("Executor diagnostic tail limit is invalid.")

    raw_stdout = bytes(stdout_tail)[-tail_bytes_limit:] if tail_bytes_limit else b""
    raw_stderr = bytes(stderr_tail)[-tail_bytes_limit:] if tail_bytes_limit else b""

    def render(scale: float) -> str:
        out_keep = int(len(raw_stdout) * scale)
        err_keep = int(len(raw_stderr) * scale)
        out_text = redact_diagnostic_text(raw_stdout[-out_keep:].decode("utf-8", errors="replace")) if out_keep else ""
        err_text = redact_diagnostic_text(raw_stderr[-err_keep:].decode("utf-8", errors="replace")) if err_keep else ""
        value = {
            "schema": "lw.exec.diag/1",
            "category": category,
            "exit_code": exit_code,
            "signal": signal,
            "oom_killed": bool(oom_killed),
            "timed_out": bool(timed_out),
            "stdout_tail": out_text,
            "stderr_tail": err_text,
            "tail_bytes_limit": tail_bytes_limit,
            "truncated": {
                "stdout": len(stdout_tail) > out_keep,
                "stderr": len(stderr_tail) > err_keep,
            },
            "redacted": True,
            "log_capture": log_capture,
            "image_digest": image_digest,
            "job_id": job_id,
        }
        return _json(value)

    def fits(value: str) -> bool:
        nested_bytes = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) - 2
        return len(value) <= MAX_DIAGNOSTICS_CHARS and nested_bytes <= MAX_DIAGNOSTICS_CHARS

    full = render(1.0)
    if fits(full):
        return full

    # Binary-search one shared scale so both streams shrink proportionally and retain their ends.
    low, high = 0.0, 1.0
    best = render(0.0)
    if not fits(best):
        raise ValueError("Executor diagnostic metadata exceeds its storage bound.")
    for _ in range(32):
        middle = (low + high) / 2
        candidate = render(middle)
        if fits(candidate):
            best, low = candidate, middle
        else:
            high = middle
    return best


def parse_diagnostics(value: str) -> dict[str, Any] | None:
    """Parse diagnostics without making older or malformed journal values fatal."""
    if not isinstance(value, str) or not value:
        return None
    try:
        decoded = json.loads(value)
    except (ValueError, TypeError, RecursionError):
        return None
    return decoded if isinstance(decoded, dict) else None
