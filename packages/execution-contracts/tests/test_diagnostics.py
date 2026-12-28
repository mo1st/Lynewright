import json

from execution_contracts.diagnostics import (
    build_diagnostics,
    parse_diagnostics,
    redact_diagnostic_text,
)


def _build(stdout=b"", stderr=b"", *, limit=3000, category="nonzero_exit", log_capture="captured"):
    return build_diagnostics(
        category=category,
        exit_code=3,
        signal=None,
        oom_killed=False,
        timed_out=False,
        stdout_tail=stdout,
        stderr_tail=stderr,
        log_capture=log_capture,
        image_digest="docker.io/library/python@sha256:" + "a" * 64,
        job_id="ej_diagnostic_test",
        tail_bytes_limit=limit,
    )


def test_redacts_required_credential_and_personal_data_patterns():
    fake_secret = "EXAMPLESECRET_" + "A" * 24
    text = "\n".join((
        "Bearer " + fake_secret,
        "API_KEY=" + fake_secret,
        "token: " + fake_secret,
        "secret='hidden' password=hidden authorization: hidden cookie=hidden",
        "sk-proj-" + "B" * 32,
        "person@example.test",
        "https://example.test/path?access_token=hidden&x=y",
        "-----BEGIN PRIVATE KEY-----\n" + "C" * 48 + "\n-----END PRIVATE KEY-----",
        "hex=" + "d" * 64,
        "base64=" + "E" * 48,
    ))

    redacted = redact_diagnostic_text(text)

    assert "[redacted]" in redacted
    for marker in ("EXAMPLESECRET_", "Bearer", "API_KEY", "hidden", "sk-proj-", "@example.test",
                   "access_token", "BEGIN PRIVATE KEY", "d" * 64, "E" * 48):
        assert marker not in redacted


def test_build_is_canonical_bounded_and_keeps_both_stream_ends():
    stdout = (b"stdout-line\n" * 10000) + b"OUT_END"
    stderr = (b"stderr-line\n" * 10000) + b"ERR_END"
    encoded = _build(stdout, stderr, limit=8000)
    parsed = json.loads(encoded)

    assert encoded == json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    assert len(encoded) <= 8192
    assert len(json.dumps(encoded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) - 2 <= 8192
    assert parsed["stdout_tail"].endswith("OUT_END")
    assert parsed["stderr_tail"].endswith("ERR_END")
    assert parsed["truncated"] == {"stdout": True, "stderr": True}
    assert len(parsed["stdout_tail"].encode("utf-8")) <= 8000
    assert len(parsed["stderr_tail"].encode("utf-8")) <= 8000


def test_size_bound_handles_two_hundred_kilobytes_and_nested_journal_storage():
    encoded = _build(b"\n" * 100_000, b"\n" * 100_000, limit=8000)
    parsed = parse_diagnostics(encoded)
    assert parsed is not None
    assert len(encoded) <= 8192
    assert len(json.dumps(encoded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) - 2 <= 8192
    assert parsed["truncated"] == {"stdout": True, "stderr": True}


def test_non_utf8_bytes_are_replaced_and_empty_or_invalid_values_parse_to_none():
    parsed = parse_diagnostics(_build(b"good\xfftail"))
    assert parsed is not None and parsed["stdout_tail"] == "good\ufffdtail"
    assert parse_diagnostics("") is None
    assert parse_diagnostics("not-json") is None
    assert parse_diagnostics("[]") is None
