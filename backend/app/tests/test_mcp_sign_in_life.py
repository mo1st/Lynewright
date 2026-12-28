"""How long an assistant stays signed in, and what a repeated or stolen renewal does."""
from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from mcp.server.auth.provider import TokenError

from app.services import mcp_oauth, runtime_limits
from app.services.mcp_oauth import MCPOAuthService
from app.tests.test_mcp_oauth import (  # noqa: F401 - oauth_db is a fixture
    ISSUER, RESOURCE, SQLiteStore, approve, exchange, oauth_db, pending, register, run_oauth_method,
)

DAY = 86400


@pytest.fixture()
def clock(monkeypatch):
    """Real time plus an offset, so stored and compared times stay consistent."""
    real, state = time.time, {"offset": 0.0}
    monkeypatch.setattr(mcp_oauth.time, "time", lambda: real() + state["offset"])

    def advance(seconds: float) -> None:
        state["offset"] += seconds

    return advance


def set_limits(connect, **values: int) -> None:
    db = connect()
    runtime_limits._schema(db)
    db.execute(
        "INSERT INTO runtime_limits VALUES(1,?,0,'test') ON CONFLICT(id) DO UPDATE SET limits_json=excluded.limits_json",
        (json.dumps(values),),
    )
    db.commit()
    db.close()


def scalar(connect, sql: str, *args):
    db = connect()
    try:
        row = db.execute(sql, args).fetchone()
        return row[0] if row else None
    finally:
        db.close()


def write(connect, sql: str, *args) -> None:
    db = connect()
    db.execute(sql, args)
    db.commit()
    db.close()


def sign_in(service, scopes=None):
    client = register(service)
    _, code = approve(service, pending(service, client, scopes=scopes), scopes)
    return client, exchange(service, client, code)[1]


def renew(service, client, token: str, scopes: list[str] | None = None):
    """What the SDK's token endpoint does: load, check the asked scopes, exchange."""
    loaded = run_oauth_method(service.load_refresh_token(client, token))
    if loaded is None:
        return None
    asked = scopes if scopes is not None else loaded.scopes
    if any(scope not in loaded.scopes for scope in asked):
        raise TokenError("invalid_scope", "not provided by refresh token")
    return run_oauth_method(service.exchange_refresh_token(client, loaded, asked))


def works(service, access: str) -> bool:
    return run_oauth_method(service.load_access_token(access)) is not None


def test_an_assistant_in_use_stays_signed_in_until_the_longest_sign_in(oauth_db, clock) -> None:
    service, _connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    for _ in range(8):  # 160 days in steps of 20: the old fixed end was day 30
        clock(20 * DAY)
        tokens = renew(service, client, tokens.refresh_token)
        assert tokens is not None and works(service, tokens.access_token)
    clock(19 * DAY)  # day 179
    tokens = renew(service, client, tokens.refresh_token)
    assert tokens is not None
    clock(1 * DAY + 60)  # past day 180, although it was used yesterday
    assert not works(service, tokens.access_token)
    assert renew(service, client, tokens.refresh_token) is None


def test_an_unused_assistant_is_signed_out_after_the_idle_limit(oauth_db, clock) -> None:
    service, _connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    clock(30 * DAY + 60)
    assert renew(service, client, tokens.refresh_token) is None


def test_a_sign_in_from_the_previous_release_benefits_from_its_next_renewal(oauth_db, clock) -> None:
    service, connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    # The previous release stored one fixed end and knew neither column nor setting.
    created = float(scalar(connect, "SELECT created_at_epoch FROM mcp_oauth_refresh_families"))
    write(connect, "UPDATE mcp_oauth_refresh_families SET expires_at_epoch=created_at_epoch+?", 30 * DAY)
    write(connect, "UPDATE mcp_oauth_refresh_tokens SET created_at_epoch=?", created)
    clock(29 * DAY)
    renewed = renew(service, client, tokens.refresh_token)
    assert renewed is not None
    end = float(scalar(connect, "SELECT expires_at_epoch FROM mcp_oauth_refresh_families"))
    assert end - created == pytest.approx(59 * DAY, abs=60)
    clock(10 * DAY)
    assert renew(service, client, renewed.refresh_token) is not None


def test_a_sign_in_that_already_ended_is_not_revived(oauth_db, clock) -> None:
    service, connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    set_limits(connect, assistant_sign_in_idle_days=90)
    clock(31 * DAY)
    assert renew(service, client, tokens.refresh_token) is None


def test_lowered_limits_apply_at_once(oauth_db, clock) -> None:
    service, connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    clock(5 * DAY)
    tokens = renew(service, client, tokens.refresh_token)
    assert works(service, tokens.access_token)
    set_limits(connect, assistant_sign_in_max_days=5)
    assert not works(service, tokens.access_token)
    assert renew(service, client, tokens.refresh_token) is None
    set_limits(connect, assistant_sign_in_idle_days=2)
    assert renew(service, client, tokens.refresh_token) is not None


def test_sign_in_settings_have_bounds_and_the_longest_sign_in_wins() -> None:
    fields = runtime_limits.FIELD_BY_KEY
    assert [(fields[key].minimum, fields[key].maximum, runtime_limits.defaults()[key]) for key in (
        "assistant_sign_in_idle_days", "assistant_sign_in_max_days", "assistant_renewal_grace_seconds",
    )] == [(1, 365, 30), (1, 365, 180), (0, 120, 30)]
    values = runtime_limits.effective({"assistant_sign_in_idle_days": 60, "assistant_sign_in_max_days": 20})
    assert values["assistant_sign_in_idle_days"] == 20
    assert runtime_limits.effective({"assistant_sign_in_max_days": 9999})["assistant_sign_in_max_days"] == 365


def test_a_lost_reply_gets_the_same_answer_again(oauth_db, clock) -> None:
    service, connect, _, _ = oauth_db
    client, first = sign_in(service)
    answer = renew(service, client, first.refresh_token)
    clock(10)
    again = renew(service, client, first.refresh_token)
    assert (again.access_token, again.refresh_token, again.scope) == (answer.access_token, answer.refresh_token, answer.scope)
    assert again.expires_in < answer.expires_in
    assert works(service, answer.access_token)
    # One chain, not two: a second valid successor would hide a thief for good.
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_refresh_tokens WHERE consumed_at_epoch IS NULL") == 1
    clock(3600)
    assert renew(service, client, answer.refresh_token) is not None


def test_repeating_does_not_extend_the_grace_time(oauth_db, clock) -> None:
    service, _connect, _, _ = oauth_db
    client, first = sign_in(service)
    answer = renew(service, client, first.refresh_token)
    clock(20)
    assert renew(service, client, first.refresh_token) is not None
    clock(20)  # 40 s after the first use, 20 s after the repeat
    assert renew(service, client, first.refresh_token) is None
    assert not works(service, answer.access_token)
    assert renew(service, client, answer.refresh_token) is None


def test_a_stolen_token_is_exposed_by_the_next_renewal(oauth_db, clock) -> None:
    service, _connect, _, _ = oauth_db
    client, first = sign_in(service)
    owner = renew(service, client, first.refresh_token)
    thief = renew(service, client, first.refresh_token)  # inside the grace time
    assert thief.refresh_token == owner.refresh_token
    clock(3600)
    stolen = renew(service, client, thief.refresh_token)
    clock(60)
    assert renew(service, client, owner.refresh_token) is None
    assert not works(service, stolen.access_token)
    assert renew(service, client, stolen.refresh_token) is None
    history = service.connection_history(service.list_connections(1)[0]["id"], 1)
    assert [item["action"] for item in history] == ["signed_out_after_reuse"]
    assert history[0]["changed_by"] == ""


def test_a_repeat_after_the_successor_was_used_is_reuse_even_inside_the_grace_time(oauth_db) -> None:
    service, _connect, _, _ = oauth_db
    client, first = sign_in(service)
    second = renew(service, client, first.refresh_token)
    third = renew(service, client, second.refresh_token)
    assert renew(service, client, first.refresh_token) is None
    assert not works(service, third.access_token)


def test_grace_can_be_switched_off_and_never_covers_another_client(oauth_db) -> None:
    service, connect, _, _ = oauth_db
    client, first = sign_in(service)
    second = renew(service, client, first.refresh_token)
    other = register(service, client_id="another-public-client")
    assert renew(service, other, first.refresh_token) is None
    assert not works(service, second.access_token)  # as before: a spent token anywhere ends the sign-in

    _, code = approve(service, pending(service, client))
    first = exchange(service, client, code)[1]
    set_limits(connect, assistant_renewal_grace_seconds=0)
    second = renew(service, client, first.refresh_token)
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_refresh_tokens WHERE successor_nonce IS NOT NULL") == 0
    assert renew(service, client, first.refresh_token) is None
    assert not works(service, second.access_token)


def test_a_token_spent_by_the_previous_release_gets_no_grace(oauth_db) -> None:
    service, connect, _, _ = oauth_db
    client, first = sign_in(service)
    second = renew(service, client, first.refresh_token)
    write(connect, "UPDATE mcp_oauth_refresh_tokens SET successor_nonce=NULL")
    assert renew(service, client, first.refresh_token) is None
    assert not works(service, second.access_token)


def test_a_repeat_is_refused_once_the_connection_is_revoked(oauth_db) -> None:
    service, _connect, _, _ = oauth_db
    client, first = sign_in(service)
    renew(service, client, first.refresh_token)
    service.revoke_connection(service.list_connections(1)[0]["id"], 1)
    assert renew(service, client, first.refresh_token) is None


def test_two_windows_that_renew_at_once_both_stay_signed_in(oauth_db) -> None:
    service, connect, _, _ = oauth_db
    client, first = sign_in(service)
    other = MCPOAuthService(SQLiteStore(connect), issuer_url=ISSUER, resource_url=RESOURCE)
    with ThreadPoolExecutor(max_workers=2) as pool:
        answers = list(pool.map(lambda worker: renew(worker, client, first.refresh_token), [service, other]))
    assert None not in answers
    assert answers[0].refresh_token == answers[1].refresh_token
    assert works(service, answers[0].access_token)
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_refresh_families WHERE revoked_at_epoch IS NOT NULL") == 0


def test_the_database_never_holds_a_usable_secret_and_old_nonces_are_forgotten(oauth_db) -> None:
    service, connect, path, _ = oauth_db
    client, first = sign_in(service)
    second = renew(service, client, first.refresh_token)
    third = renew(service, client, second.refresh_token)
    assert third.refresh_token.startswith("lwr_") and len(third.refresh_token) == len(first.refresh_token)
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_refresh_tokens WHERE successor_nonce IS NOT NULL") == 1
    stored = path.read_bytes()
    for token in (first, second, third):
        assert token.refresh_token.encode() not in stored
        assert token.access_token.encode() not in stored
    # The nonce alone is worthless: the answer also needs the spent token itself.
    nonce = scalar(connect, "SELECT successor_nonce FROM mcp_oauth_refresh_tokens WHERE successor_nonce IS NOT NULL")
    assert mcp_oauth._next_secret("lwr_", "", nonce) != third.refresh_token
    assert mcp_oauth._next_secret("lwr_", second.refresh_token, nonce) == third.refresh_token


def test_a_long_sign_in_is_cleaned_up_completely(oauth_db, clock) -> None:
    service, connect, _, _ = oauth_db
    client, _tokens = sign_in(service)
    family = scalar(connect, "SELECT family_id FROM mcp_oauth_refresh_families")
    db = connect()
    db.executemany(
        "INSERT INTO mcp_oauth_refresh_tokens (token_hash,family_id,scopes_json,created_at_epoch,consumed_at_epoch) VALUES (?,?,'[]',0,0)",
        [(f"spent-{index}", family) for index in range(450)])
    db.commit()
    db.close()
    clock(32 * DAY)
    for _ in range(3):  # each new request removes a bounded number of rows
        pending(service, client)
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_refresh_tokens") == 0
    pending(service, client)
    assert scalar(connect, "SELECT COUNT(*) FROM mcp_oauth_refresh_families") == 0


def test_the_connection_list_says_when_a_sign_in_ends(oauth_db, clock) -> None:
    service, _connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    shown = service.list_connections(1)[0]
    now = mcp_oauth.time.time()
    assert shown["status"] == "signed_in"
    assert shown["signed_in_until"] == pytest.approx(now + 30 * DAY, abs=60)
    assert shown["reconnect_by"] == pytest.approx(now + 180 * DAY, abs=60)
    actor = service.actor_for_access_token(run_oauth_method(service.load_access_token(tokens.access_token)))
    assert service.sign_in_status(actor) == {"signed_in_until": shown["signed_in_until"], "reconnect_by": shown["reconnect_by"]}
    clock(31 * DAY)
    ended = service.list_connections(1)[0]
    assert (ended["status"], ended["signed_in_until"], ended["reconnect_by"]) == ("signed_out", None, None)
    assert ended["last_used_at"] == shown["last_used_at"]


def test_the_previous_release_still_works_on_the_changed_database(oauth_db) -> None:
    """Its statements name their columns, so rows it writes simply have no value in the new ones."""
    service, connect, _, _ = oauth_db
    client, tokens = sign_in(service)
    db = connect()
    for table, columns in {
        "mcp_oauth_grants": {"scope_edits_json", "replaced_by_grant_id"},
        "mcp_oauth_refresh_tokens": {"successor_nonce"},
    }.items():
        info = {row["name"]: row for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
        assert all(info[name]["notnull"] == 0 for name in columns)
    db.close()
    MCPOAuthService.ensure_schema(connect())  # repeating the migration is harmless
    assert renew(service, client, tokens.refresh_token) is not None


def test_the_list_warns_before_a_sign_in_ends_for_good(oauth_db, clock) -> None:
    service, connect, _, _ = oauth_db
    client, tokens = sign_in(service)

    def soon() -> bool:
        return service.list_connections(1)[0]["reconnect_soon"]

    assert soon() is False
    for _ in range(7):  # day 161, used all along
        clock(23 * DAY)
        tokens = renew(service, client, tokens.refresh_token)
    assert soon() is False
    clock(10 * DAY)  # day 171 of 180
    assert soon() is True
    set_limits(connect, assistant_reconnect_warning_days=0)
    assert soon() is False
