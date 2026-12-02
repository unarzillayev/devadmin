import asyncio
import gc
import hashlib
import hmac
import inspect
import logging
import re
import threading
import time
import warnings
from unittest.mock import AsyncMock, Mock

import pytest
from itsdangerous import URLSafeTimedSerializer
from tortoise.validators import MinLengthValidator, RegexValidator

import devadmin.auth.login as login_module

from devadmin.auth import (
    SESSION_COOKIE,
    Session,
    SessionSigner,
    authenticate,
    check_csrf,
    ip_allowed,
    load_actor,
    new_session,
    password_fingerprint,
)
from tests.app.models import Account

KEY = "k-0123456789abcdef"
OTHER_KEY = "other-0123456789abcdef"
PWD = "b" * 32
time_now = time.time()


def test_session_roundtrip_and_tamper():
    signer = SessionSigner(KEY, max_age=28800)
    token = signer.dumps(new_session(7, PWD))
    assert signer.loads(token).user_pk == "7"
    assert signer.loads(_tampered(token, -2)) is None
    assert SessionSigner(OTHER_KEY, 28800).loads(token) is None


def _tampered(token: str, index: int) -> str:
    index %= len(token)
    replacement = "A" if token[index] != "A" else "B"
    return token[:index] + replacement + token[index + 1 :]


def test_session_payload_tamper_is_rejected():
    signer = SessionSigner(KEY, max_age=28800)
    token = signer.dumps(new_session(7, PWD))
    assert signer.loads(_tampered(token, 0)) is None


def test_session_expires(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: time_now)
    signer = SessionSigner(KEY, max_age=28800)
    token = signer.dumps(new_session(7, PWD))
    monkeypatch.setattr(time, "time", lambda: time_now + 28801)
    assert signer.loads(token) is None


def test_csrf_accepts_form_or_header():
    session = new_session(1, PWD)
    assert check_csrf(session, session.csrf, None) and check_csrf(session, None, session.csrf)
    assert not check_csrf(session, "x", None) and not check_csrf(session, None, None)


async def test_authenticate(db, config, superuser, plain_user):
    assert (await authenticate(config, "ROOT@b.uz", "pw")).id == superuser.id
    assert await authenticate(config, "root@b.uz", "wrong") is None
    assert await authenticate(config, "user@b.uz", "pw") is None


async def test_no_password_hash_never_calls_verify(db, make_config, google_only_superuser):
    verify = Mock(side_effect=AssertionError("must not be called"))
    assert await authenticate(make_config(verify_password=verify), "google@b.uz", "anything") is None
    verify.assert_not_called()


async def test_revoked_flag_ends_the_session(db, config, superuser):
    session = _session_for(config, superuser)
    assert await load_actor(config, session) is not None
    superuser.is_superuser = False
    await superuser.save()
    assert await load_actor(config, session) is None


@pytest.mark.parametrize("allowed, address, ok", [
    ([], "8.8.8.8", True), (["10.0.0.0/8"], "10.1.2.3", True),
    (["10.0.0.0/8"], "8.8.8.8", False), (["1.2.3.4"], "1.2.3.4", True), (["1.2.3.4"], "garbage", False),
])
def test_ip_allowed(allowed, address, ok):
    assert ip_allowed(allowed, address) is ok


def test_cookie_name():
    assert SESSION_COOKIE == "devadmin_session"


def test_new_session_shape(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1_700_000_000.9)
    session = new_session(42, PWD)
    assert session.user_pk == "42"
    assert session.issued_at == 1_700_000_000
    assert len(session.csrf) == 64 and int(session.csrf, 16) >= 0
    assert new_session(42, PWD).csrf != session.csrf


def test_session_roundtrip_keeps_every_field():
    signer = SessionSigner(KEY, max_age=28800)
    session = new_session("abc", PWD)
    assert signer.loads(signer.dumps(session)) == session


def test_short_secret_key_is_rejected():
    with pytest.raises(ValueError):
        SessionSigner("k", max_age=28800)
    with pytest.raises(ValueError):
        SessionSigner("x" * 15, max_age=28800)
    SessionSigner("x" * 16, max_age=28800)


@pytest.mark.parametrize("value", ["", "garbage", "a.b.c", "ü.ü.ü", "\x00", "\ud800", "a" * 10000, None, 5, b"x"])
def test_loads_garbage_is_none(value):
    assert SessionSigner(KEY, max_age=28800).loads(value) is None


def test_loads_rejects_another_salt():
    token = URLSafeTimedSerializer(
        KEY, salt="devadmin.other", signer_kwargs={"digest_method": hashlib.sha256}
    ).dumps({"user_pk": "1", "issued_at": int(time.time()), "csrf": "a" * 64, "pwd": PWD})
    assert SessionSigner(KEY, max_age=28800).loads(token) is None


def test_loads_rejects_default_sha1_signature():
    signer = SessionSigner(KEY, max_age=28800)
    sha1_token = URLSafeTimedSerializer(KEY, salt="devadmin.session").dumps(
        {"user_pk": "1", "issued_at": int(time.time()), "csrf": "a" * 64, "pwd": PWD}
    )
    assert signer.loads(sha1_token) is None


def _signed(payload) -> str:
    return URLSafeTimedSerializer(
        KEY, salt="devadmin.session", signer_kwargs={"digest_method": hashlib.sha256}
    ).dumps(payload)


def test_loads_accepts_a_well_formed_foreign_token():
    now = int(time.time())
    token = _signed({"user_pk": "1", "issued_at": now, "csrf": "a" * 64, "pwd": PWD})
    assert SessionSigner(KEY, max_age=28800).loads(token) == Session(user_pk="1", issued_at=now, csrf="a" * 64, pwd=PWD)


@pytest.mark.parametrize("payload", [
    "1",
    ["1", 0, "a" * 64],
    {"user_pk": "1", "issued_at": 0},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": ""},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": "b" * 31},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": "b" * 64},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": "B" * 32},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": None},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": 7},
    {"user_pk": "1", "issued_at": "NOW-AS-TEXT", "csrf": "a" * 64, "pwd": PWD},
    {"user_pk": 1, "issued_at": "NOW", "csrf": "a" * 64, "pwd": PWD},
    {"user_pk": "", "issued_at": "NOW", "csrf": "a" * 64, "pwd": PWD},
    {"user_pk": None, "issued_at": "NOW", "csrf": "a" * 64, "pwd": PWD},
    {"user_pk": "1", "issued_at": True, "csrf": "a" * 64, "pwd": PWD},
    {"user_pk": "1", "issued_at": 1.5, "csrf": "a" * 64, "pwd": PWD},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "", "pwd": PWD},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "short", "pwd": PWD},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "Z" * 64, "pwd": PWD},
    {"user_pk": "1", "issued_at": "NOW", "csrf": 7, "pwd": PWD},
    {"user_pk": "1", "issued_at": "NOW", "csrf": "a" * 64, "pwd": PWD, "extra": 1},
])
def test_loads_rejects_wrong_shape(payload):
    if isinstance(payload, dict) and payload.get("issued_at") == "NOW":
        payload = {**payload, "issued_at": int(time.time())}
    if isinstance(payload, dict) and payload.get("issued_at") == "NOW-AS-TEXT":
        payload = {**payload, "issued_at": str(int(time.time()))}
    assert SessionSigner(KEY, max_age=28800).loads(_signed(payload)) is None


def test_loads_rejects_session_issued_in_the_future():
    signer = SessionSigner(KEY, max_age=28800)
    now = int(time.time())
    assert signer.loads(signer.dumps(Session(user_pk="1", issued_at=now + 3600, csrf="a" * 64, pwd=PWD))) is None
    assert signer.loads(signer.dumps(Session(user_pk="1", issued_at=now + 30, csrf="a" * 64, pwd=PWD))) is not None


def test_loads_rejects_old_session_signed_again():
    signer = SessionSigner(KEY, max_age=28800)
    now = int(time.time())
    assert signer.loads(signer.dumps(Session(user_pk="1", issued_at=now - 28801, csrf="a" * 64, pwd=PWD))) is None
    assert signer.loads(signer.dumps(Session(user_pk="1", issued_at=now - 28000, csrf="a" * 64, pwd=PWD))) is not None


def test_loads_rejects_token_signed_in_the_future(monkeypatch):
    signer = SessionSigner(KEY, max_age=28800)
    monkeypatch.setattr(time, "time", lambda: time_now + 3600)
    token = signer.dumps(new_session(1, PWD))
    monkeypatch.setattr(time, "time", lambda: time_now)
    assert signer.loads(token) is None


@pytest.mark.parametrize("value", [123, b"bytes", ["list"], "", "é" * 64, "\ud800", "x" * 100_000])
def test_csrf_rejects_odd_values(value):
    session = new_session(1, PWD)
    assert check_csrf(session, value, None) is False
    assert check_csrf(session, None, value) is False


def test_csrf_one_bad_value_does_not_hide_a_good_one():
    session = new_session(1, PWD)
    assert check_csrf(session, "wrong", session.csrf)
    assert check_csrf(session, session.csrf, 5)
    assert not check_csrf(session, session.csrf.upper(), None)


def test_csrf_session_without_token_never_matches():
    assert not check_csrf(Session(user_pk="1", issued_at=0, csrf="", pwd=PWD), "", "")


async def test_authenticate_strips_the_login(db, config, superuser):
    assert (await authenticate(config, "  root@b.uz\t", "pw")).id == superuser.id


async def test_authenticate_does_not_strip_the_password(db, config, superuser):
    assert await authenticate(config, "root@b.uz", " pw") is None


async def test_authenticate_unknown_login(db, config, superuser):
    assert await authenticate(config, "nobody@b.uz", "pw") is None


async def test_authenticate_login_is_not_a_pattern(db, config, superuser):
    assert await authenticate(config, "root@b_uz", "pw") is None
    assert await authenticate(config, "root@%", "pw") is None


@pytest.mark.parametrize("login, password", [("", "pw"), ("   ", "pw"), ("root@b.uz", ""), (None, "pw"), ("root@b.uz", None)])
async def test_authenticate_empty_input_issues_no_query(db, make_config, superuser, count_queries, login, password):
    verify = Mock(return_value=True)
    with count_queries() as counter:
        assert await authenticate(make_config(verify_password=verify), login, password) is None
    assert counter.count == 0
    verify.assert_not_called()


@pytest.mark.parametrize("login, password", [
    ("root@b.uz\x00", "pw"),
    ("r\x00oot@b.uz", "pw"),
    ("a" * 321, "pw"),
    ("root@b.uz", "p" * 4097),
])
async def test_authenticate_hostile_input_issues_no_query(db, make_config, superuser, count_queries, login, password):
    verify = Mock(return_value=True)
    with count_queries() as counter:
        assert await authenticate(make_config(verify_password=verify), login, password) is None
    assert counter.count == 0
    verify.assert_not_called()


async def test_authenticate_accepts_inputs_at_the_limits(db, make_config, count_queries):
    stored_login = "a" * 250 + "@b.uz"
    await Account.create(email=stored_login, password_hash="hash:long", is_superuser=True)
    verify = Mock(return_value=True)
    config = make_config(verify_password=verify)
    assert await authenticate(config, stored_login, "p" * 4096) is not None
    verify.assert_called_once_with("p" * 4096, "hash:long")
    verify.reset_mock()
    with count_queries() as counter:
        assert await authenticate(config, "b" * 255, "pw") is None
    assert counter.count == 2
    with count_queries() as counter:
        assert await authenticate(config, "a" * 256, "pw") is None
        assert await authenticate(config, "a" * 320, "pw") is None
    assert counter.count == 0
    assert verify.call_args_list == [(("pw", "hash:long"),)] * 3


async def test_authenticate_wrong_password(db, config, superuser):
    assert await authenticate(config, "root@b.uz", "PW") is None


async def test_authenticate_right_password_without_flag(db, make_config, plain_user):
    verify = Mock(side_effect=lambda plain, hashed: hashed == "hash:" + plain)
    assert await authenticate(make_config(verify_password=verify), "user@b.uz", "pw") is None
    verify.assert_called_once_with("pw", "hash:pw")


async def test_authenticate_inactive_superuser(db, config, superuser):
    superuser.is_active = False
    await superuser.save()
    assert await authenticate(config, "root@b.uz", "pw") is None


async def test_authenticate_logins_differing_by_case(db, config, superuser):
    other = await Account.create(email="Root@b.uz", password_hash="hash:other", is_superuser=True)
    assert (await authenticate(config, "root@b.uz", "pw")).id == superuser.id
    assert await authenticate(config, "root@b.uz", "other") is None
    assert (await authenticate(config, "Root@b.uz", "other")).id == other.id
    assert await authenticate(config, "Root@b.uz", "pw") is None
    assert await authenticate(config, "ROOT@b.uz", "pw") is None
    assert await authenticate(config, "ROOT@b.uz", "other") is None


async def test_authenticate_empty_hash_never_calls_verify(db, make_config):
    await Account.create(email="empty@b.uz", password_hash="", is_superuser=True)
    verify = Mock(side_effect=AssertionError("must not be called"))
    assert await authenticate(make_config(verify_password=verify), "empty@b.uz", "") is None
    assert await authenticate(make_config(verify_password=verify), "empty@b.uz", "x") is None
    verify.assert_not_called()


async def test_authenticate_empty_string_hash_is_never_verified(db, make_config):
    await Account.create(email="empty@b.uz", password_hash="", is_superuser=True)
    verify = Mock(return_value=True)
    assert await authenticate(make_config(verify_password=verify), "empty@b.uz", "x") is None
    verify.assert_not_called()


async def test_authenticate_verify_that_raises_is_a_failure(db, make_config, superuser):
    verify = Mock(side_effect=RuntimeError("bad hash format"))
    assert await authenticate(make_config(verify_password=verify), "root@b.uz", "pw") is None
    verify.assert_called_once()


async def test_authenticate_verify_cancellation_propagates(db, make_config, superuser):
    verify = Mock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await authenticate(make_config(verify_password=verify), "root@b.uz", "pw")


@pytest.mark.parametrize("result", [1, "yes", [True], object(), None, False])
async def test_authenticate_verify_must_return_true(db, make_config, superuser, result):
    assert await authenticate(make_config(verify_password=lambda plain, hashed: result), "root@b.uz", "pw") is None


async def test_authenticate_async_verify(db, make_config, superuser):
    good = AsyncMock(return_value=True)
    bad = AsyncMock(return_value=False)
    failing = AsyncMock(side_effect=ValueError("broken"))
    assert (await authenticate(make_config(verify_password=good), "root@b.uz", "pw")).id == superuser.id
    assert await authenticate(make_config(verify_password=bad), "root@b.uz", "pw") is None
    assert await authenticate(make_config(verify_password=failing), "root@b.uz", "pw") is None
    good.assert_awaited_once_with("pw", "hash:pw")


async def test_unknown_login_verifies_against_a_remembered_hash(db, make_config, superuser):
    await Account.create(email="second@b.uz", password_hash="hash:second", is_superuser=True)
    verify = Mock(side_effect=lambda plain, hashed: hashed == "hash:" + plain)
    config = make_config(verify_password=verify)
    assert await authenticate(config, "second@b.uz", "wrong") is None
    verify.reset_mock()
    assert await authenticate(config, "nobody@b.uz", "guess") is None
    verify.assert_called_once_with("guess", "hash:second")


async def test_cold_config_verifies_unknown_login_against_a_stored_hash(db, make_config, superuser):
    verify = Mock(return_value=True)
    assert await authenticate(make_config(verify_password=verify), "nobody@b.uz", "guess") is None
    verify.assert_called_once_with("guess", "hash:pw")


async def test_cold_dummy_hash_is_looked_up_once(db, make_config, superuser, count_queries):
    verify = Mock(return_value=False)
    config = make_config(verify_password=verify)
    with count_queries() as counter:
        for _ in range(3):
            assert await authenticate(config, "nobody@b.uz", "guess") is None
    assert counter.count == 3 * 2 + 1
    assert verify.call_count == 3


async def test_cold_dummy_hash_skips_empty_hashes(db, make_config, google_only_superuser, superuser):
    await Account.create(email="empty@b.uz", password_hash="", is_superuser=True)
    verify = Mock(return_value=False)
    assert await authenticate(make_config(verify_password=verify), "nobody@b.uz", "guess") is None
    verify.assert_called_once_with("guess", "hash:pw")


async def test_missing_dummy_hash_is_not_looked_up_every_attempt(
    db, make_config, google_only_superuser, count_queries, monkeypatch
):
    await Account.create(email="empty@b.uz", password_hash="", is_superuser=True)
    verify = Mock(return_value=True)
    config = make_config(verify_password=verify)
    with count_queries() as counter:
        for _ in range(3):
            assert await authenticate(config, "nobody@b.uz", "guess") is None
    assert counter.count == 3 * 2 + 1
    verify.assert_not_called()
    later = login_module.monotonic() + login_module.DUMMY_HASH_RETRY_SECONDS + 1
    monkeypatch.setattr(login_module, "monotonic", lambda: later)
    with count_queries() as counter:
        assert await authenticate(config, "nobody@b.uz", "guess") is None
    assert counter.count == 2 + 1


async def test_dummy_verification_never_succeeds_and_ignores_errors(db, make_config, superuser):
    calls = []

    def verify(plain, hashed):
        calls.append(hashed)
        if len(calls) > 1:
            raise RuntimeError("boom")
        return True

    config = make_config(verify_password=verify)
    assert await authenticate(config, "root@b.uz", "pw") is not None
    assert await authenticate(config, "nobody@b.uz", "pw") is None
    assert calls == ["hash:pw", "hash:pw"]


async def test_dummy_verification_is_per_config(db, make_config, superuser):
    await Account.create(email="second@b.uz", password_hash="hash:second", is_superuser=True)
    second = await Account.get(email="second@b.uz")
    assert await authenticate(make_config(), "second@b.uz", "second") is not None
    await second.delete()
    verify = Mock(return_value=True)
    assert await authenticate(make_config(verify_password=verify), "nobody@b.uz", "pw") is None
    verify.assert_called_once_with("pw", "hash:pw")


async def test_no_hash_skips_dummy_verification(db, make_config, superuser, google_only_superuser):
    verify = Mock(side_effect=lambda plain, hashed: hashed == "hash:" + plain)
    config = make_config(verify_password=verify)
    assert await authenticate(config, "root@b.uz", "pw") is not None
    verify.reset_mock()
    assert await authenticate(config, "google@b.uz", "anything") is None
    verify.assert_not_called()


async def test_load_actor_returns_the_user(db, config, superuser):
    actor = await load_actor(config, _session_for(config, superuser))
    assert actor.id == superuser.id


@pytest.mark.parametrize("user_pk", ["garbage", "", "1.5", "99999999999999999999", "١"])
async def test_load_actor_garbage_key(db, config, superuser, user_pk):
    session = Session(user_pk=user_pk, issued_at=int(time.time()), csrf="a" * 64, pwd=PWD)
    assert await load_actor(config, session) is None


async def test_load_actor_deleted_user(db, config, superuser):
    session = _session_for(config, superuser)
    await superuser.delete()
    assert await load_actor(config, session) is None


async def test_load_actor_deactivated_user(db, config, superuser):
    session = _session_for(config, superuser)
    superuser.is_active = False
    await superuser.save()
    assert await load_actor(config, session) is None


def _session_for(config, user) -> Session:
    return new_session(user.id, password_fingerprint(config.secret_key, user.password_hash))


@pytest.mark.parametrize("emptied", [None, ""])
async def test_load_actor_refuses_a_user_without_a_password_hash(db, config, superuser, emptied):
    session = _session_for(config, superuser)
    superuser.password_hash = emptied
    await superuser.save()
    assert await load_actor(config, session) is None


async def test_a_session_issued_before_a_password_change_no_longer_authenticates(db, config, superuser):
    before = _session_for(config, superuser)
    assert (await load_actor(config, before)).id == superuser.id
    await Account.filter(id=superuser.id).update(password_hash="hash:new")
    assert await load_actor(config, before) is None
    after = _session_for(config, await Account.get(id=superuser.id))
    assert (await load_actor(config, after)).id == superuser.id


@pytest.mark.parametrize("pwd", ["0" * 32, "", "b" * 31, "é" * 32, None])
async def test_load_actor_refuses_a_wrong_or_missing_fingerprint(db, config, superuser, pwd):
    session = Session(user_pk=str(superuser.id), issued_at=int(time.time()), csrf="a" * 64, pwd=pwd)
    assert await load_actor(config, session) is None


async def test_load_actor_refuses_a_fingerprint_made_with_another_key(db, config, superuser):
    session = new_session(superuser.id, password_fingerprint(OTHER_KEY, superuser.password_hash))
    assert await load_actor(config, session) is None


async def test_a_google_only_superuser_cannot_hold_a_session(db, config, google_only_superuser):
    assert password_fingerprint(config.secret_key, google_only_superuser.password_hash) is None
    for pwd in (PWD, password_fingerprint(config.secret_key, "")):
        session = Session(str(google_only_superuser.id), int(time.time()), "a" * 64, pwd)
        assert await load_actor(config, session) is None


def test_password_fingerprint_shape():
    fingerprint = password_fingerprint(KEY, "hash:pw")
    assert re.fullmatch(r"[0-9a-f]{32}", fingerprint)
    assert password_fingerprint(KEY, "hash:pw") == fingerprint
    assert password_fingerprint(KEY, b"hash:pw") == fingerprint
    assert password_fingerprint(OTHER_KEY, "hash:pw") != fingerprint
    assert password_fingerprint(KEY, "hash:other") != fingerprint
    assert fingerprint != hmac.new(KEY.encode(), b"hash:pw", hashlib.sha256).hexdigest()[:32]
    for empty in (None, "", b"", 0, ["hash:pw"]):
        assert password_fingerprint(KEY, empty) is None


def test_new_session_carries_the_fingerprint():
    assert new_session(1, PWD).pwd == PWD


@pytest.mark.parametrize("allowed, address, ok", [
    (["2001:db8::/32"], "2001:db8::1", True),
    (["2001:db8::/32"], "2001:db9::1", False),
    (["::1"], "::1", True),
    (["10.0.0.0/8"], "::ffff:10.1.2.3", True),
    (["10.0.0.0/8"], "::ffff:11.1.2.3", False),
    (["::ffff:0:0/96"], "::ffff:10.1.2.3", True),
    (["10.0.0.0/8"], "::1", False),
    (["::/0"], "10.1.2.3", False),
    (["not-a-network", "10.0.0.0/8"], "10.1.2.3", True),
    (["not-a-network", 7, None, "10.0.0.0/33"], "10.1.2.3", False),
    (["10.1.2.3/8"], "10.200.0.1", True),
    (["10.0.0.0/8"], None, False),
    (["10.0.0.0/8"], "", False),
    (["10.0.0.0/8"], "localhost", False),
    (["10.0.0.0/8"], "10.1.2.3:8080", False),
    (["10.0.0.0/8"], " 10.1.2.3", False),
    (["10.0.0.0/8"], "10.1.2.3, 8.8.8.8", False),
    (["10.0.0.0/8"], 167838211, False),
    (["fe80::/10"], "fe80::1%eth0", True),
    ([], None, True),
])
def test_ip_allowed_more(allowed, address, ok):
    assert ip_allowed(allowed, address) is ok


def _signed_at(monkeypatch, moment: float, session: Session | None = None) -> str:
    signer = SessionSigner(KEY, max_age=28800)
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: moment)
        return signer.dumps(session or new_session(1, PWD))


@pytest.mark.parametrize("ahead, ok", [(30, True), (60, True), (61, False)])
def test_loads_tolerates_small_clock_skew(monkeypatch, ahead, ok):
    token = _signed_at(monkeypatch, time_now + ahead)
    monkeypatch.setattr(time, "time", lambda: time_now)
    assert (SessionSigner(KEY, max_age=28800).loads(token) is not None) is ok


@pytest.mark.parametrize("ahead, ok", [(30, True), (61, False)])
def test_loads_skew_applies_to_the_session_issue_time(monkeypatch, ahead, ok):
    issued = Session(user_pk="1", issued_at=int(time_now) + ahead, csrf="a" * 64, pwd=PWD)
    token = _signed_at(monkeypatch, time_now, issued)
    monkeypatch.setattr(time, "time", lambda: time_now)
    assert (SessionSigner(KEY, max_age=28800).loads(token) is not None) is ok


@pytest.mark.parametrize("later, ok", [(28800, True), (28801, False)])
def test_loads_max_age_boundary(monkeypatch, later, ok):
    token = _signed_at(monkeypatch, time_now)
    monkeypatch.setattr(time, "time", lambda: time_now + later)
    assert (SessionSigner(KEY, max_age=28800).loads(token) is not None) is ok


def _hash_check(plain: str, hashed: str) -> bool:
    return hashed == "hash:" + plain


async def test_sync_verifier_runs_off_the_event_loop_thread(db, make_config, superuser):
    threads = []

    def verify(plain, hashed):
        threads.append(threading.get_ident())
        return _hash_check(plain, hashed)

    assert await authenticate(make_config(verify_password=verify), "root@b.uz", "pw") is not None
    assert len(threads) == 1 and threads[0] != threading.get_ident()


async def test_async_verifier_runs_on_the_loop(db, make_config, superuser):
    threads = []

    async def verify(plain, hashed):
        threads.append(threading.get_ident())
        return _hash_check(plain, hashed)

    config = make_config(verify_password=verify)
    assert await authenticate(config, "root@b.uz", "pw") is not None
    assert await authenticate(config, "root@b.uz", "wrong") is None
    assert threads == [threading.get_ident()] * 2


async def test_sync_verifier_returning_a_coroutine(db, make_config, superuser):
    async def check(plain, hashed):
        return _hash_check(plain, hashed)

    config = make_config(verify_password=lambda plain, hashed: check(plain, hashed))
    assert (await authenticate(config, "root@b.uz", "pw")).id == superuser.id
    assert await authenticate(config, "root@b.uz", "wrong") is None


def _blocking_verifier():
    started = threading.Event()
    release = threading.Event()

    def verify(plain, hashed):
        started.set()
        release.wait(2)
        return _hash_check(plain, hashed)

    return verify, started, release


async def test_slow_verifier_does_not_block_the_loop(db, make_config, superuser):
    verify, started, release = _blocking_verifier()
    ticks = 0

    async def ticker():
        nonlocal ticks
        while True:
            ticks += 1
            await asyncio.sleep(0.001)

    login = asyncio.create_task(authenticate(make_config(verify_password=verify), "root@b.uz", "pw"))
    progress = asyncio.create_task(ticker())
    try:
        assert await asyncio.to_thread(started.wait, 2)
        before = ticks
        await asyncio.sleep(0.05)
        assert ticks > before
        assert not login.done()
    finally:
        release.set()
        progress.cancel()
    assert (await login).id == superuser.id


async def test_cancelling_authenticate_during_verification_propagates(db, make_config, superuser):
    verify, started, release = _blocking_verifier()
    login = asyncio.create_task(authenticate(make_config(verify_password=verify), "root@b.uz", "pw"))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        login.cancel()
        with pytest.raises(asyncio.CancelledError):
            await login
    finally:
        release.set()


async def test_exact_login_needs_one_exact_lookup(db, config, adapter, superuser, monkeypatch):
    seen = []
    original = adapter.query

    async def recording(model, query, offset, limit):
        seen.append([(flt.path, flt.op, flt.value) for flt in query.filters])
        return await original(model, query, offset, limit)

    monkeypatch.setattr(adapter, "query", recording)
    assert await authenticate(config, "root@b.uz", "pw") is not None
    assert seen == [[("email", "eq", "root@b.uz")]]
    seen.clear()
    assert await authenticate(config, "ROOT@b.uz", "pw") is not None
    assert seen == [[("email", "eq", "ROOT@b.uz")], [("email", "iexact", "ROOT@b.uz")]]


@pytest.mark.parametrize("is_async", [False, True])
async def test_raising_verifier_is_logged_without_secrets(db, make_config, superuser, caplog, is_async):
    def fail(plain, hashed):
        raise ValueError(f"cannot parse {hashed} for {plain} detail-text")

    async def fail_async(plain, hashed):
        fail(plain, hashed)

    config = make_config(verify_password=fail_async if is_async else fail)
    with caplog.at_level(logging.WARNING, logger="devadmin"):
        assert await authenticate(config, "root@b.uz", "s3cret-pw") is None
    records = [record for record in caplog.records if record.name == "devadmin"]
    assert len(records) == 1
    record = records[0]
    assert record.levelno == logging.WARNING and record.exc_info is None
    assert "ValueError" in record.getMessage()
    for secret in ("s3cret-pw", "hash:pw", "detail-text", "root@b.uz"):
        assert secret not in caplog.text


def test_loads_rejects_old_signature_over_fresh_payload(monkeypatch):
    late = Session(user_pk="1", issued_at=int(time_now) + 28800, csrf="a" * 64, pwd=PWD)
    token = _signed_at(monkeypatch, time_now, late)
    monkeypatch.setattr(time, "time", lambda: time_now + 28801)
    assert SessionSigner(KEY, max_age=28800).loads(token) is None
    monkeypatch.setattr(time, "time", lambda: time_now + 28800)
    assert SessionSigner(KEY, max_age=28800).loads(token) is not None


def _failing_exact_lookup(adapter, monkeypatch) -> list[str]:
    seen = []
    original = adapter.query

    async def query(model, query, offset, limit):
        ops = [flt.op for flt in query.filters]
        seen.extend(ops)
        if "eq" in ops:
            raise ValueError("rejected by a validator: " + str(query.filters[0].value))
        return await original(model, query, offset, limit)

    monkeypatch.setattr(adapter, "query", query)
    return seen


async def test_failing_exact_lookup_falls_back_to_case_insensitive(db, make_config, adapter, superuser, monkeypatch, caplog):
    seen = _failing_exact_lookup(adapter, monkeypatch)
    verify = Mock(side_effect=_hash_check)
    config = make_config(verify_password=verify)
    with caplog.at_level(logging.DEBUG, logger="devadmin"):
        assert (await authenticate(config, "root@b.uz", "pw")).id == superuser.id
        verify.reset_mock()
        assert await authenticate(config, "nobody@b.uz", "guess") is None
    verify.assert_called_once_with("guess", "hash:pw")
    assert seen == ["eq", "iexact", "eq", "iexact"]
    assert not [record for record in caplog.records if record.name.startswith("devadmin")]


@pytest.mark.parametrize("validator", [MinLengthValidator(5), RegexValidator(r"[^@]+@[^@]+", re.IGNORECASE)])
async def test_login_rejected_by_a_column_validator_is_not_an_error(db, make_config, superuser, monkeypatch, validator):
    email = Account._meta.fields_map["email"]
    monkeypatch.setattr(email, "validators", [*email.validators, validator])
    verify = Mock(side_effect=_hash_check)
    config = make_config(verify_password=verify)
    assert await authenticate(config, "ab", "pw") is None
    verify.assert_called_once_with("pw", "hash:pw")
    assert (await authenticate(config, "ROOT@b.uz", "pw")).id == superuser.id


async def test_cancelling_during_a_sync_verifier_closes_its_coroutine(db, make_config, superuser):
    started = threading.Event()
    release = threading.Event()
    produced = []

    async def check(plain, hashed):
        return _hash_check(plain, hashed)

    def verify(plain, hashed):
        started.set()
        release.wait(2)
        produced.append(check(plain, hashed))
        return produced[-1]

    login = asyncio.create_task(authenticate(make_config(verify_password=verify), "root@b.uz", "pw"))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        login.cancel()
        with pytest.raises(asyncio.CancelledError):
            await login
    finally:
        release.set()
    for _ in range(200):
        if produced and inspect.getcoroutinestate(produced[0]) == inspect.CORO_CLOSED:
            break
        await asyncio.sleep(0.01)
    assert inspect.getcoroutinestate(produced[0]) == inspect.CORO_CLOSED
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        produced.clear()
        gc.collect()
    assert not [warning for warning in caught if issubclass(warning.category, RuntimeWarning)]


async def test_cold_dummy_hash_looks_past_leading_empty_hashes(db, make_config):
    for number in range(10):
        await Account.create(email=f"empty{number}@b.uz", password_hash="", is_superuser=True)
    await Account.create(email="real@b.uz", password_hash="hash:real", is_superuser=False)
    verify = Mock(return_value=True)
    assert await authenticate(make_config(verify_password=verify), "nobody@b.uz", "guess") is None
    verify.assert_called_once_with("guess", "hash:real")


def test_user_model_and_filter_query_are_public(db, config):
    from devadmin.adapters.base import Filter, Query
    from devadmin.auth.login import filter_query, user_model

    assert user_model(config) is Account
    flt = Filter("email", "eq", "a@b.uz")
    assert filter_query(flt) == Query(filters=[flt], search=[], ordering=[], joins=[])
    assert filter_query() == Query(filters=[], search=[], ordering=[], joins=[])
    assert login_module._user_model is user_model and login_module._query is filter_query
    import devadmin.auth

    assert "user_model" not in devadmin.auth.__all__ and "filter_query" not in devadmin.auth.__all__


def test_cli_uses_the_public_helpers():
    import devadmin.cli as cli

    assert cli.user_model is login_module.user_model and cli.filter_query is login_module.filter_query
