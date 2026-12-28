"""Bearer media tokens must never reach logs or the application log table."""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

import pytest

TOKEN = "FAKEtoken_abcDEF123-xyz.789"


def _redact(text: str) -> str:
    from app.services.log_redaction import redact_media_tokens
    return redact_media_tokens(text)


@pytest.mark.parametrize("prefix", ["/api/media/u/", "/api/media/l/"])
def test_helper_redacts_token_segment(prefix):
    assert _redact(f"{prefix}{TOKEN}") == f"{prefix}<redacted>"
    assert _redact(f"{prefix}{TOKEN}/") == f"{prefix}<redacted>/"
    assert _redact(f"{prefix}{TOKEN}?tenant_id=t1&x=2") == f"{prefix}<redacted>?tenant_id=t1&x=2"
    assert _redact(f"{prefix}{TOKEN}#frag") == f"{prefix}<redacted>#frag"
    sentence = f'PUT {prefix}{TOKEN} returned 500; again "{prefix}{TOKEN}" and {prefix}{TOKEN}\nend'
    out = _redact(sentence)
    assert TOKEN not in out
    assert out.count("<redacted>") == 3
    assert "returned 500" in out and out.endswith("end")


def test_helper_handles_prefixed_urls_and_leaves_other_text_alone():
    assert _redact(f"https://h.example/base/api/media/l/{TOKEN}?tenant_id=abc") == \
        "https://h.example/base/api/media/l/<redacted>?tenant_id=abc"
    for untouched in ("/api/media/", "/api/media/library/x", "/api/health", "GET /api/media/l/", "", "plain text"):
        assert _redact(untouched) == untouched
    assert _redact(f"{'/api/media/u/'}{TOKEN}") == _redact(_redact(f"/api/media/u/{TOKEN}"))


def test_uvicorn_access_filter_rewrites_args_and_message():
    from app.services.log_redaction import UvicornAccessRedactionFilter
    for method, path in (
        ("PUT", f"/api/media/u/{TOKEN}"),
        ("GET", f"/api/media/l/{TOKEN}?tenant_id=x"),
        ("GET", f"/prefix/api/media/l/{TOKEN}/"),
    ):
        record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                                   ("10.0.0.1:59456", method, path, "1.1", 200), None)
        assert UvicornAccessRedactionFilter().filter(record) is True
        text = record.getMessage()
        assert TOKEN not in text and "<redacted>" in text
        assert f'"{method} ' in text and text.endswith("200")
    plain = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                              ("c", "GET", "/api/health", "1.1", 200), None)
    UvicornAccessRedactionFilter().filter(plain)
    assert plain.getMessage() == 'c - "GET /api/health HTTP/1.1" 200'
    unusual = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, f"GET /api/media/l/{TOKEN}", (), None)
    UvicornAccessRedactionFilter().filter(unusual)
    assert TOKEN not in unusual.getMessage()


def test_filter_is_installed_on_uvicorn_access_logger(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from app.main import app
    _env(monkeypatch, tmp_path)
    logger = logging.getLogger("uvicorn.access")
    for item in list(logger.filters):
        logger.removeFilter(item)
    with TestClient(app):
        pass
    probe = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                              ("c", "GET", f"/api/media/l/{TOKEN}", "1.1", 200), None)
    assert all(f.filter(probe) for f in logger.filters)
    assert TOKEN not in probe.getMessage()


def _env(monkeypatch, tmp_path: Path) -> Path:
    db = tmp_path / "api.sqlite3"
    monkeypatch.setenv("LYNEWRIGHT_DB_PATH", str(db))
    monkeypatch.setenv("LYNEWRIGHT_ADMIN_TOKEN", "redaction-test")
    monkeypatch.setenv("LYNEWRIGHT_RUNTIME_WORKER_ENABLED", "0")
    monkeypatch.setenv("LYNEWRIGHT_OPERATOR_AUTOMATION_ENABLED", "0")
    monkeypatch.setenv("LYNEWRIGHT_DISABLE_BACKGROUND_SCHEDULERS", "1")
    monkeypatch.setenv("LYNEWRIGHT_MANAGED_MEDIA_DIR", str(tmp_path / "media"))
    return db


def _db_text(db: Path) -> str:
    connection = sqlite3.connect(db)
    try:
        rows = connection.execute("SELECT * FROM application_logs").fetchall()
    finally:
        connection.close()
    return "\n".join(str(r) for r in rows)


def test_requests_through_app_never_log_or_persist_the_token(monkeypatch, tmp_path, caplog):
    from fastapi.testclient import TestClient
    from app.main import app
    db = _env(monkeypatch, tmp_path)
    caplog.set_level(logging.DEBUG)
    with TestClient(app, raise_server_exceptions=False) as client:
        for method, path in (
            ("put", f"/api/media/u/{TOKEN}"),
            ("delete", f"/api/media/u/{TOKEN}"),
            ("get", f"/api/media/l/{TOKEN}?tenant_id=x"),
            ("head", f"/api/media/l/{TOKEN}?tenant_id=x"),
            ("get", f"/api/media/l/{TOKEN}/extra"),
        ):
            response = getattr(client, method)(path)
            assert response.status_code >= 400
            assert TOKEN not in response.text
    texts = [record.getMessage() for record in caplog.records] + [caplog.text]
    assert texts and all(TOKEN not in text for text in texts)
    assert all(TOKEN not in str(record.__dict__) for record in caplog.records)
    stored = _db_text(db)
    assert "returned 4" in stored  # the failures were persisted, just not the bearer
    assert TOKEN not in stored


def test_log_event_scrubs_tokens_from_message_details_exception_and_path(monkeypatch, tmp_path, caplog):
    from app.services.application_logging import log_event
    db = _env(monkeypatch, tmp_path)
    caplog.set_level(logging.DEBUG)
    url = f"https://h.example/api/media/l/{TOKEN}?tenant_id=t1"
    try:
        raise RuntimeError(f"fetch failed for {url}")
    except RuntimeError as exc:
        log_event(level="error", category="http", source="test", message=f"GET {url} returned 500",
                  details={"url": url, "nested": {"items": [f"/api/media/u/{TOKEN}"]}},
                  exc=exc, request_path=f"/prefix/api/media/u/{TOKEN}")
    assert TOKEN not in caplog.text
    stored = _db_text(db)
    assert "returned 500" in stored and "tenant_id=t1" in stored
    assert TOKEN not in stored
