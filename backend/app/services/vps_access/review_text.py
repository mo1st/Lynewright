"""Text a person reads before approving: complete, honest about what is hidden, and free of display tricks."""
from __future__ import annotations

import difflib
import re
import unicodedata

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)")
_KEY_BLOCK = "PRIVATE KEY-----"


def visible(text: str) -> str:
    """Escape characters that a terminal or chat could hide, reorder or act on."""
    result = []
    for char in text:
        if char in "\n\t" or unicodedata.category(char) not in {"Cc", "Cf", "Cs", "Co", "Zl", "Zp"}:
            result.append(char)
        else:
            result.append(f"<U+{ord(char):04X}>")
    return "".join(result)


def contains_private_key(text: str) -> bool:
    return _KEY_BLOCK in text


def _lines(text: str) -> list[str]:
    # Only "\n" ends a line here; str.splitlines also splits on characters that editors show inside a line.
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + ([parts[-1]] if parts[-1] else [])


def _all_crlf(text: str) -> bool:
    return "\r" in text and text.count("\r") == text.count("\r\n") == text.count("\n")


def review_diff(path: str, old: str, new: str) -> tuple[str, list[int]]:
    """Return the redacted unified diff and the new line numbers whose value is hidden from the reader."""
    from app.services.vps_access.redaction import redact_text

    if _all_crlf(new) and (not old or _all_crlf(old)):
        old, new = old.replace("\r\n", "\n"), new.replace("\r\n", "\n")
    label = visible(path)
    output, hidden, line_number, in_hunk = [], [], 0, False
    for line in difflib.unified_diff(_lines(old), _lines(new), fromfile="a/" + label, tofile="b/" + label):
        header = _HUNK.match(line)
        body, newline = (line[:-1], True) if line.endswith("\n") else (line, False)
        # One line at a time, so a marker on one line cannot hide the lines that follow it.
        safe, count = redact_text(body)
        if header:
            line_number, in_hunk = int(header.group(1)) - 1, True
        elif in_hunk:
            if line.startswith(("+", " ")):
                line_number += 1
            if line.startswith("+") and count:
                hidden.append(line_number)
        output.append(visible(safe) + "\n" + ("" if newline else "\\ No newline at end of file\n"))
    return "".join(output), hidden


__all__ = ["contains_private_key", "review_diff", "visible"]
