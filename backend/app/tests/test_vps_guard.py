from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest

from app.services.vps_access.audit import AuditLog
from app.services.vps_access.guard import AccessDenied, PathGuard
from app.services.vps_access.policy import AccessPolicy, DEFAULT_DENY_GLOBS, ProjectPolicy, load_policy
from app.services.vps_access.redaction import redact_text


def _guard(root: Path, *, writable: bool = True) -> PathGuard:
    project = ProjectPolicy(
        "sample", str(root), writable, (), (), (), log_source="journal",
    )
    return PathGuard(AccessPolicy({"sample": project}, DEFAULT_DENY_GLOBS, ()))


@pytest.mark.parametrize(
    "path",
    ["../x", "a/../../x", "/etc/passwd", r"C:\Windows\win.ini", "\x00"],
)
def test_rejects_traversal_absolute_and_nul_paths(tmp_path: Path, path: str) -> None:
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(AccessDenied) as error:
        _guard(root).resolve("sample", path)
    assert error.value.code == "outside_root"


def test_percent_encoded_traversal_is_a_literal_filename(tmp_path: Path) -> None:
    root = tmp_path / "project"
    literal = root / "%2e%2e"
    literal.mkdir(parents=True)
    file_path = literal / "allowed.txt"
    file_path.write_text("ok", encoding="utf-8")
    assert _guard(root).resolve("sample", "%2e%2e/allowed.txt") == str(file_path)


def test_symlink_escape_is_rejected_and_internal_symlink_is_allowed(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    inside = root / "inside"
    inside.mkdir()
    (inside / "ok.txt").write_text("inside", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("outside", encoding="utf-8")
    try:
        (root / "escape").symlink_to(outside, target_is_directory=True)
        (root / "alias").symlink_to(inside, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")

    guard = _guard(root)
    with pytest.raises(AccessDenied) as error:
        guard.resolve("sample", "escape/secret.txt")
    assert error.value.code == "symlink_escape"
    assert guard.resolve("sample", "alias/ok.txt") == str(inside / "ok.txt")


def test_write_rejects_hardlinks(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    file_path = root / "file.txt"
    file_path.write_text("data", encoding="utf-8")
    try:
        os.link(file_path, tmp_path / "second-name")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"hardlinks unavailable: {exc}")
    with pytest.raises(AccessDenied) as error:
        _guard(root).resolve("sample", "file.txt", for_write=True)
    assert error.value.code == "hardlink"


@pytest.mark.skipif(os.name == "nt", reason="FIFOs are POSIX-only")
def test_rejects_fifo(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    os.mkfifo(root / "pipe")
    with pytest.raises(AccessDenied) as error:
        _guard(root).resolve("sample", "pipe")
    assert error.value.code == "special_file"


@pytest.mark.parametrize(
    "path",
    [".env", "config/prod.key", "x/.git/config", "data/lynewright.sqlite3"],
)
def test_default_sensitive_file_patterns_apply_to_every_component(tmp_path: Path, path: str) -> None:
    root = tmp_path / "project"
    root.mkdir()
    with pytest.raises(AccessDenied) as error:
        _guard(root).resolve("sample", path)
    assert error.value.code == "denied_name"


def test_unknown_and_read_only_projects_are_denied(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    guard = _guard(root, writable=False)
    with pytest.raises(AccessDenied) as unknown:
        guard.resolve("missing", "file.txt")
    assert unknown.value.code == "unknown_project"
    with pytest.raises(AccessDenied) as readonly:
        guard.resolve("sample", "file.txt", for_write=True)
    assert readonly.value.code == "not_writable"


def test_example_policy_is_valid(tmp_path: Path) -> None:
    example = Path(__file__).parent.parent / "resources" / "vps_access_policy.example.json"
    document = json.loads(example.read_text(encoding="utf-8"))
    assert all(item["root"].startswith("/") for item in document["projects"].values())
    for project_id, item in document["projects"].items():
        item["root"] = str(tmp_path / project_id)
        item["environment"] = "test"
    document["deny_paths"] = [str(tmp_path / f"denied-{index}") for index, _ in enumerate(document["deny_paths"])]
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(document), encoding="utf-8")
    policy = load_policy(str(policy_file))
    assert set(policy.projects) == {"lynewright-backend", "example-line", "media-store"}
    assert policy.projects["media-store"].writable is False
    assert "docker.sock" in policy.deny_globs


def test_open_for_read_and_policy_unknown_keys(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    (root / "read.txt").write_bytes(b"contents")
    with _guard(root).open_for_read("sample", "read.txt") as stream:
        assert stream.read() == b"contents"

    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({
        "projects": {"sample": {"root": str(root), "writable": True, "unexpected": "x"}},
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown keys"):
        load_policy(str(policy_file))


def test_policy_requires_environment_and_rejects_owner_placeholders(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps({
        "projects": {"sample": {"root": str(root), "writable": False, "environment": "production",
                                  "log_source": "spool"}},
        "deny_globs": ["<YOU DECIDE: private media>"],
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="placeholder"):
        load_policy(str(policy_file))
    policy_file.write_text(json.dumps({"projects": {"sample": {"root": str(root), "writable": False}}}), encoding="utf-8")
    with pytest.raises(ValueError, match="requires root, writable and environment"):
        load_policy(str(policy_file))


def test_open_for_read_refuses_hardlinks(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    source = root / "hard-out"
    source.write_text("outside", encoding="utf-8")
    try:
        os.link(source, tmp_path / "outside.txt")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"hardlinks unavailable: {exc}")
    with pytest.raises(AccessDenied) as error:
        _guard(root).open_for_read("sample", "hard-out")
    assert error.value.code == "hardlink_refused"


def test_redacts_each_contract_secret_kind_from_output_and_audit(tmp_path: Path) -> None:
    media_token = "M" * 43
    samples = [
        ("Bearer bearerSecretValue123", "bearer"),
        ("eyJhbGci.eyJzdWI.signaturePart", "jwt"),
        ("AKIA" + "A" * 16, "aws"),
        ("AIza" + "g" * 24, "google_api_key"),
        ("EAA" + "m" * 24, "meta_token"),
        ("ya29." + "o" * 24, "oauth"),
        ("-----BEGIN RSA PRIVATE KEY-----\nprivate-material\n-----END RSA PRIVATE KEY-----", "private_key"),
        ('CLIENT_SECRET="namedSecretValue"', "key"),
        ("https://example.test/?X-Amz-Signature=urlSecretValue&ok=yes", "url"),
        (f"https://example.test/api/media/l/{media_token}", "media_link"),
    ]
    for secret, kind in samples:
        output, count = redact_text(secret)
        assert secret not in output
        assert f"[REDACTED:{kind}]" in output
        assert count >= 1

    db = sqlite3.connect(":memory:")
    audit = AuditLog(db, now=lambda: 123.0)
    secret = "uniqueAuditSecretValue"
    audit.record(
        actor="operator",
        tool="vps.files.read",
        project_id="sample",
        target="file.txt",
        outcome="success",
        detail={"content": f"api_key={secret}"},
    )
    stored = repr(db.execute("SELECT * FROM vps_audit").fetchone())
    assert secret not in stored
    assert audit.verify_chain()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE vps_audit SET outcome='tampered'")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM vps_audit")

    db.execute(
        "INSERT INTO vps_audit "
        "(audit_id,occurred_at,actor,tool,project_id,target,outcome,detail_json,prev_hash,row_hash) "
        "VALUES('forged',124,'operator','test','sample','.','success','{}','wrong','wrong')"
    )
    assert not audit.verify_chain()
