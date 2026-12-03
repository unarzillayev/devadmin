import hashlib
from importlib import resources
import re
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qs, unquote, urlsplit

import pytest
from itsdangerous import URLSafeTimedSerializer
from starlette.requests import Request

import devadmin.history
from devadmin import ConfigError, ModelAdmin, SimpleFilter, create_admin
from devadmin.adapters.base import Filter
from devadmin.auth import SESSION_COOKIE, Session, SessionSigner, new_session, password_fingerprint
from devadmin.core.site import model_label, plural_label
from devadmin.web.deps import nav_groups, url
from tests.app.admin import BookAdmin
from tests.app.kinds import Gadget
from tests.app.models import Account, Author, Book, Status
from tests.conftest import csrf_of, form_of, login, post_form

SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
}


async def test_anonymous_is_sent_to_login(client):
    response = await client.get("/dev-admin/m/models.Book/")
    assert response.status_code == 303
    assert response.headers["location"].endswith("/dev-admin/login?next=%2Fdev-admin%2Fm%2Fmodels.Book%2F")


async def test_login_sets_a_scoped_cookie(client, superuser):
    response = await login(client, "root@b.uz", "pw")
    cookie = response.headers["set-cookie"]
    assert "devadmin_session=" in cookie and "HttpOnly" in cookie
    assert "SameSite=strict" in cookie and "Path=/dev-admin" in cookie
    assert response.headers["cache-control"] == "no-store"


async def test_wrong_password_is_recorded(client, superuser, adapter):
    response = await login(client, "root@b.uz", "bad")
    assert response.status_code == 401 and "Wrong email or password." in response.text
    assert [e.kind for e in await adapter.history.recent(0, 10)] == ["login_failed"]


async def test_post_without_csrf_is_rejected(logged_in):
    assert (await logged_in.post("/dev-admin/logout")).status_code == 403


async def test_next_cannot_leave_the_panel(client, superuser):
    response = await login(client, "root@b.uz", "pw", next="https://evil.example/")
    assert response.headers["location"] == "/dev-admin/"


async def test_blocked_address_gets_403(make_client, superuser):
    client = make_client(allowed_ips=["10.0.0.0/8"], client_ip=lambda request: "8.8.8.8")
    assert (await client.get("/dev-admin/login")).status_code == 403


async def test_index_lists_models_by_group(logged_in):
    page = await logged_in.get("/dev-admin/")
    assert "Books" in page.text and "Devadmin" not in page.text


async def test_list_page_shows_rows_and_rejects_unknown_params(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/?q=war&o=-1")
    assert page.status_code == 200 and "War and Peace" in page.text
    assert (await logged_in.get("/dev-admin/m/models.Book/?author__name=x")).status_code == 400
    assert (await logged_in.get("/dev-admin/m/models.Nope/")).status_code == 404


async def test_panel_is_not_in_the_host_openapi(client):
    schema = (await client.get("/openapi.json")).json()
    assert not any(path.startswith("/dev-admin") for path in schema["paths"])


def _cookie_headers(response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _clears(response, name: str) -> bool:
    return any(header.startswith(f"{name}=") and "Max-Age=0" in header for header in _cookie_headers(response))


def _links(html: str) -> list[str]:
    return [unescape(href) for href in re.findall(r'href="([^"]*)"', html)]


def _query(link: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(link).query, keep_blank_values=True)


def _sort_link(html: str, label: str) -> str:
    match = re.search(r'<th[^>]*>\s*<a href="([^"]*)"[^>]*>\s*' + re.escape(label), html)
    assert match is not None, f"no sort link for {label}"
    return unescape(match[1])


def _sorted_columns(html: str) -> list[tuple[str, str | None, str | None]]:
    found = []
    for attrs, body in re.findall(r"<th([^>]*)>(.*?)</th>", html, re.S):
        sort = re.search(r'aria-sort="([^"]*)"', attrs)
        arrow = re.search(r'<span class="arrow ([^"]*)" aria-hidden="true"></span>', body)
        if sort or arrow:
            label = re.sub(r"<[^>]+>", "", body).strip()
            found.append((label, sort[1] if sort else None, arrow[1] if arrow else None))
    return found


async def test_anonymous_post_is_refused_not_redirected(client, superuser):
    response = await client.post("/dev-admin/logout")
    assert response.status_code == 403 and "location" not in response.headers


async def test_anonymous_unknown_model_is_redirected_like_any_page(client):
    response = await client.get("/dev-admin/m/models.Nope/")
    assert response.status_code == 303 and "models.Nope" not in response.text


async def test_anonymous_head_is_redirected(client):
    response = await client.head("/dev-admin/")
    assert response.status_code == 303


async def test_revoked_flag_ends_the_session_and_clears_the_cookie(logged_in, superuser):
    await Account.filter(id=superuser.id).update(is_superuser=False)
    response = await logged_in.get("/dev-admin/m/models.Book/?p=2")
    assert response.status_code == 303
    assert response.headers["location"] == "/dev-admin/login?next=%2Fdev-admin%2Fm%2Fmodels.Book%2F%3Fp%3D2"
    assert _clears(response, SESSION_COOKIE)


def _session(client, user) -> Session:
    return new_session(user.pk, password_fingerprint(client.devadmin.config.secret_key, user.password_hash))


@pytest.mark.parametrize("pwd", ["0" * 32, None])
async def test_a_cookie_with_a_wrong_or_missing_fingerprint_is_refused(client, superuser, pwd):
    signer = SessionSigner(client.devadmin.config.secret_key, max_age=28800)
    good = _session(client, superuser)
    if pwd is None:
        payload = {"user_pk": good.user_pk, "issued_at": good.issued_at, "csrf": good.csrf}
        value = URLSafeTimedSerializer(
            client.devadmin.config.secret_key, salt="devadmin.session", signer_kwargs={"digest_method": hashlib.sha256}
        ).dumps(payload)
    else:
        value = signer.dumps(Session(good.user_pk, good.issued_at, good.csrf, pwd))
    client.cookies.set(SESSION_COOKIE, value)
    response = await client.get("/dev-admin/")
    assert response.status_code == 303 and _clears(response, SESSION_COOKIE)
    client.cookies.set(SESSION_COOKIE, signer.dumps(good))
    assert (await client.get("/dev-admin/")).status_code == 200


async def test_a_password_change_ends_every_existing_session(make_client, superuser):
    first, second = make_client(), make_client()
    assert (await login(first, "root@b.uz", "pw")).status_code == 303
    assert (await login(second, "root@b.uz", "pw")).status_code == 303
    await Account.filter(id=superuser.id).update(password_hash="hash:new")
    for client in (first, second):
        response = await client.get("/dev-admin/")
        assert response.status_code == 303 and _clears(response, SESSION_COOKIE)
    assert (await login(first, "root@b.uz", "pw")).status_code == 401
    assert (await login(first, "root@b.uz", "new")).status_code == 303
    assert (await first.get("/dev-admin/")).status_code == 200


async def test_tampered_cookie_is_rejected_and_cleared(client, superuser):
    signer = SessionSigner(client.devadmin.config.secret_key, max_age=28800)
    value = signer.dumps(_session(client, superuser))
    client.cookies.set(SESSION_COOKIE, value[:-4] + ("AAAA" if not value.endswith("AAAA") else "BBBB"))
    response = await client.get("/dev-admin/")
    assert response.status_code == 303 and _clears(response, SESSION_COOKIE)


async def test_cookie_signed_with_another_key_is_rejected(client, superuser):
    other = SessionSigner("another-secret-key-0123456789", max_age=28800)
    client.cookies.set(SESSION_COOKIE, other.dumps(_session(client, superuser)))
    assert (await client.get("/dev-admin/")).status_code == 303


async def test_expired_cookie_is_rejected(client, superuser, monkeypatch):
    signer = SessionSigner(client.devadmin.config.secret_key, max_age=28800)
    now = time.time()
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: now - 28801)
        value = signer.dumps(_session(client, superuser))
    client.cookies.set(SESSION_COOKIE, value)
    response = await client.get("/dev-admin/")
    assert response.status_code == 303 and _clears(response, SESSION_COOKIE)


async def test_csrf_token_in_the_header_is_accepted(logged_in):
    response = await logged_in.post("/dev-admin/logout", headers={"X-CSRF-Token": csrf_of(logged_in)})
    assert response.status_code == 303 and response.headers["location"] == "/dev-admin/login"
    assert _clears(response, SESSION_COOKIE)


async def test_csrf_token_in_the_form_is_accepted(logged_in):
    response = await post_form(logged_in, "/dev-admin/logout", {})
    assert response.status_code == 303 and response.headers["location"] == "/dev-admin/login"


async def test_wrong_csrf_token_is_refused(logged_in):
    wrong = "0" * 64
    assert (await logged_in.post("/dev-admin/logout", headers={"X-CSRF-Token": wrong})).status_code == 403
    assert (await logged_in.post("/dev-admin/logout", data={"_csrf": wrong})).status_code == 403
    assert (await logged_in.get("/dev-admin/")).status_code == 200


async def test_login_without_the_pre_session_cookie_is_refused(client, superuser, adapter):
    form = await client.get("/dev-admin/login")
    token = re.search(r'name="_csrf" value="([^"]+)"', form.text)[1]
    client.cookies.delete("devadmin_csrf")
    response = await client.post("/dev-admin/login", data={"login": "root@b.uz", "password": "pw", "_csrf": token})
    assert response.status_code == 403 and SESSION_COOKIE not in response.headers.get("set-cookie", "")
    assert await adapter.history.recent(0, 10) == []


async def test_login_with_a_mismatching_token_is_refused(client, superuser):
    await client.get("/dev-admin/login")
    response = await client.post("/dev-admin/login", data={"login": "root@b.uz", "password": "pw", "_csrf": "f" * 64})
    assert response.status_code == 403


async def test_login_issues_a_new_session_and_drops_the_pre_session_cookie(client, superuser, adapter):
    form = await client.get("/dev-admin/login")
    before = re.search(r'name="_csrf" value="([^"]+)"', form.text)[1]
    response = await client.post("/dev-admin/login", data={"login": "root@b.uz", "password": "pw", "_csrf": before})
    assert response.status_code == 303 and response.headers["location"] == "/dev-admin/"
    assert _clears(response, "devadmin_csrf")
    assert csrf_of(client) != before
    entries = await adapter.history.recent(0, 10)
    assert [(e.kind, e.actor_repr, e.changes) for e in entries] == [("login", "root@b.uz", [])]
    assert (await client.get("/dev-admin/")).status_code == 200


async def test_session_cookie_attributes(client, superuser):
    response = await login(client, "root@b.uz", "pw")
    session = next(h for h in _cookie_headers(response) if h.startswith(f"{SESSION_COOKIE}="))
    assert "HttpOnly" in session and "SameSite=strict" in session and "Path=/dev-admin" in session
    assert "Max-Age=28800" in session and "Secure" not in session


async def test_secure_cookies_are_marked_secure(make_client, superuser):
    client = make_client(secure_cookies=True)
    form = await client.get("/dev-admin/login")
    assert all("Secure" in header for header in _cookie_headers(form))


async def test_wrong_password_refills_the_login_but_not_the_password(client, superuser):
    response = await login(client, '<x>"@b.uz', "secret-typed")
    assert response.status_code == 401 and "Wrong email or password." in response.text
    assert "&lt;x&gt;&#34;@b.uz" in response.text and "<x>" not in response.text
    assert "secret-typed" not in response.text


async def test_failed_login_records_the_typed_login_truncated(client, superuser, adapter):
    await login(client, "a" * 300, "pw")
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "login_failed" and entry.actor_repr == "a" * 255 and entry.changes == []


async def test_rate_limiter_refusal_gives_429(make_client, superuser, adapter):
    seen = []

    async def limiter(request, login_value):
        seen.append(login_value)
        return False

    client = make_client(login_rate_limiter=limiter)
    response = await login(client, "root@b.uz", "pw")
    assert response.status_code == 429 and "Too many attempts. Try again later." in response.text
    assert seen == ["root@b.uz"] and SESSION_COOKIE not in response.headers.get("set-cookie", "")


async def test_rate_limiter_allowing_lets_the_login_through(make_client, superuser):
    async def limiter(request, login_value):
        return True

    response = await login(make_client(login_rate_limiter=limiter), "root@b.uz", "pw")
    assert response.status_code == 303


async def test_rate_limiter_receives_the_stripped_case_folded_login(make_client, superuser):
    seen = []

    async def limiter(request, login_value):
        seen.append(login_value)
        return True

    response = await login(make_client(login_rate_limiter=limiter), "  ROOT@B.UZ ", "pw")
    assert response.status_code == 303 and seen == ["root@b.uz"]


async def test_a_limiter_keyed_on_the_login_refuses_every_spelling(make_client, superuser, adapter):
    attempts: dict[str, int] = {}

    async def limiter(request, login_value):
        attempts[login_value] = attempts.get(login_value, 0) + 1
        return attempts[login_value] <= 2

    client = make_client(login_rate_limiter=limiter)
    spellings = ("root@b.uz", " Root@b.uz", "ROOT@B.UZ  ")
    statuses = [(await login(client, spelling, "bad")).status_code for spelling in spellings]
    assert statuses == [401, 401, 429]
    refused = await login(client, "\tRoot@B.uz", "pw")
    assert refused.status_code == 429 and SESSION_COOKIE not in refused.headers.get("set-cookie", "")
    assert attempts == {"root@b.uz": 4}
    assert [(e.kind, e.actor_repr) for e in await adapter.history.recent(0, 10)] == [
        ("login_failed", "Root@b.uz"),
        ("login_failed", "root@b.uz"),
    ]


async def test_failed_login_records_the_typed_login_stripped(client, superuser, adapter):
    await login(client, "  Someone@B.uz \t", "pw")
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "login_failed" and entry.actor_repr == "Someone@B.uz"


async def test_broken_history_does_not_break_login(client, superuser, adapter, monkeypatch, caplog):
    async def broken(action, changes):
        raise RuntimeError("history table is gone")

    monkeypatch.setattr(adapter.history, "insert", broken)
    assert (await login(client, "root@b.uz", "bad")).status_code == 401
    assert (await login(client, "root@b.uz", "pw")).status_code == 303
    assert "history table is gone" in caplog.text


@pytest.mark.parametrize(
    "target",
    [
        "//evil.example/dev-admin/",
        "/\\evil.example/",
        "https://evil.example/dev-admin/",
        "/elsewhere/",
        "/dev-adminx/",
        "/dev-admin/m/\nx",
        "/dev-admin/../elsewhere",
        "dev-admin/",
    ],
)
async def test_unsafe_next_falls_back_to_the_index(client, superuser, target):
    response = await login(client, "root@b.uz", "pw", next=target)
    assert response.status_code == 303 and response.headers["location"] == "/dev-admin/"


@pytest.mark.parametrize("target", ["/dev-admin/m/models.Book/?q=war&p=2", "/dev-admin"])
async def test_safe_next_is_followed(client, superuser, target):
    response = await login(client, "root@b.uz", "pw", next=target)
    assert response.headers["location"] == target


async def test_next_from_the_redirect_round_trips(client, superuser):
    first = await client.get("/dev-admin/m/models.Book/?o=-1")
    target = _query(first.headers["location"])["next"][0]
    response = await login(client, "root@b.uz", "pw", next=target)
    assert response.headers["location"] == "/dev-admin/m/models.Book/?o=-1"


async def test_login_page_redirects_when_already_signed_in(logged_in):
    response = await logged_in.get("/dev-admin/login")
    assert response.status_code == 303 and response.headers["location"] == "/dev-admin/"


async def test_login_page_keeps_next_in_the_form(client):
    page = await client.get("/dev-admin/login", params={"next": "/dev-admin/m/models.Book/"})
    assert page.status_code == 200 and 'value="/dev-admin/m/models.Book/"' in page.text
    assert any(h.startswith("devadmin_csrf=") and "HttpOnly" in h for h in _cookie_headers(page))


@pytest.mark.parametrize("path", ["/dev-admin/", "/dev-admin/nowhere", "/dev-admin/static/devadmin.css"])
async def test_security_headers_on_every_kind_of_response(client, logged_in, path):
    anonymous = await client.get(path)
    signed_in = await logged_in.get(path)
    for response in (anonymous, signed_in):
        for name, value in SECURITY_HEADERS.items():
            assert response.headers[name] == value, (path, response.status_code, name)
    assert {anonymous.status_code, signed_in.status_code} <= {200, 303, 404}


async def test_security_headers_on_login_errors_and_the_ip_block(make_client, superuser):
    client = make_client(allowed_ips=["10.0.0.0/8"], client_ip=lambda request: "8.8.8.8")
    for response in (await client.get("/dev-admin/login"), await client.get("/dev-admin/static/htmx.min.js")):
        assert response.status_code == 403
        assert all(response.headers[name] == value for name, value in SECURITY_HEADERS.items())


async def test_allowed_address_passes(make_client, superuser):
    client = make_client(allowed_ips=["10.0.0.0/8"], client_ip=lambda request: "10.1.2.3")
    assert (await client.get("/dev-admin/login")).status_code == 200


async def test_without_client_ip_the_peer_address_is_checked(make_client, superuser):
    assert (await make_client(allowed_ips=["127.0.0.1"]).get("/dev-admin/login")).status_code == 200
    assert (await make_client(allowed_ips=["10.0.0.0/8"]).get("/dev-admin/login")).status_code == 403


async def test_client_ip_raising_is_treated_as_not_allowed(make_client, superuser):
    def broken(request):
        raise RuntimeError("no header")

    assert (await make_client(allowed_ips=["10.0.0.0/8"], client_ip=broken).get("/dev-admin/login")).status_code == 403


async def test_client_ip_is_recorded_with_the_login(make_client, superuser, adapter):
    from devadmin.adapters.tortoise.models import DevadminAction

    await login(make_client(client_ip=lambda request: "203.0.113.9"), "root@b.uz", "pw")
    assert [action.ip for action in await DevadminAction.all()] == ["203.0.113.9"]


def test_bad_allowed_ip_entry_fails_at_creation(make_config):
    with pytest.raises(ConfigError, match="'10.0.0.300'"):
        create_admin(make_config(allowed_ips=["10.0.0.0/8", "10.0.0.300"]))


async def test_ready_fails_fast_on_a_bad_configuration(db, make_config):
    admin = create_admin(make_config(user_model="models.Nope"))
    try:
        with pytest.raises(ConfigError, match="user_model"):
            await admin.state.devadmin.ready()
    finally:
        devadmin.history.bind(None)


async def test_create_admin_binds_the_history_proxy(db, make_config, author, adapter):
    admin = create_admin(make_config())
    try:
        async with devadmin.history.action(actor=None, summary="renamed") as recorder:
            before = devadmin.history.snapshot(author)
            author.name = "Lev Tolstoy"
            await author.save()
            await recorder.record_update(author, before=before)
        [entry] = await adapter.history.recent(0, 10)
        assert entry.summary == "renamed" and admin.state.devadmin.site.get("models.Author").label == "Author"
    finally:
        devadmin.history.bind(None)


async def test_server_error_shows_a_generic_page(make_logged_in, books, caplog):
    class BrokenAdmin(ModelAdmin):
        def get_queryset_filters(self, request):
            raise RuntimeError("secret internal detail")

    client = make_logged_in(overrides={"models.Book": BrokenAdmin})
    response = await client.get("/dev-admin/m/models.Book/")
    assert response.status_code == 500 and "secret internal detail" not in response.text
    assert "Something went wrong" in response.text
    assert all(response.headers[name] == value for name, value in SECURITY_HEADERS.items())
    assert "secret internal detail" in caplog.text


async def test_bad_request_message_is_escaped(logged_in, books):
    response = await logged_in.get("/dev-admin/m/models.Book/", params={"<b>x</b>": "1"})
    assert response.status_code == 400
    assert "unknown parameter" in response.text and "&lt;b&gt;x&lt;/b&gt;" in response.text
    assert "<b>x</b>" not in response.text


async def test_index_links_every_visible_model_and_recent_actions(logged_in):
    page = await logged_in.get("/dev-admin/")
    links = _links(page.text)
    assert "/dev-admin/m/models.Book/" in links and "/dev-admin/m/models.Account/" in links
    assert "/dev-admin/history" in links
    assert "root@b.uz" in page.text and 'action="/dev-admin/logout"' in page.text
    assert '<body hx-boost="true">' in page.text


async def test_hidden_model_is_absent_from_the_index_and_its_list_is_404(make_logged_in):
    class HiddenTagAdmin(ModelAdmin):
        def has_view_permission(self, request, obj=None):
            return False

    client = make_logged_in(overrides={"models.Tag": HiddenTagAdmin})
    page = await client.get("/dev-admin/")
    assert "/dev-admin/m/models.Tag/" not in _links(page.text) and ">Tags<" not in page.text
    assert (await client.get("/dev-admin/m/models.Tag/")).status_code == 404


async def test_excluded_model_is_404(make_logged_in):
    client = make_logged_in(exclude_models=["models.Tag"])
    assert (await client.get("/dev-admin/m/models.Tag/")).status_code == 404


async def test_read_only_model_has_a_badge_and_no_add_link(make_logged_in):
    client = make_logged_in(read_only_models=["models.Tag"])
    tags = await client.get("/dev-admin/m/models.Tag/")
    assert "(read-only)" in tags.text and "/dev-admin/m/models.Tag/add" not in _links(tags.text)
    books = await client.get("/dev-admin/m/models.Book/")
    assert "(read-only)" not in books.text and "/dev-admin/m/models.Book/add" in _links(books.text)


async def test_list_rows_link_to_the_change_page(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert f"/dev-admin/m/models.Book/{books[0].id}/" in _links(page.text)


async def test_boolean_cells_have_a_text_alternative(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert '<span class="bool yes"><span class="visually-hidden">Yes</span></span>' in page.text
    assert '<span class="bool no"><span class="visually-hidden">No</span></span>' in page.text
    assert "✓" not in page.text and "✗" not in page.text


async def test_markup_in_a_cell_is_escaped(logged_in, author):
    await Book.create(title="<b>bold</b> & co", isbn="x-1", price=1, status="draft", author=author)
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert "&lt;b&gt;bold&lt;/b&gt; &amp; co" in page.text and "<b>bold</b>" not in page.text


async def test_search_box_only_when_the_model_has_search_fields(make_logged_in, books):
    class NoSearchAdmin(ModelAdmin):
        search_fields = []

    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": NoSearchAdmin})
    book_page = await client.get("/dev-admin/m/models.Book/?q=war")
    assert 'name="q"' in book_page.text and 'value="war"' in book_page.text
    assert 'name="q"' not in (await client.get("/dev-admin/m/models.Tag/")).text


async def test_search_form_keeps_filters_and_sort_but_not_the_page(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/?status=draft&o=2&p=1")
    form = re.search(r'<form class="search".*?</form>', page.text, re.S)[0]
    hidden = dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', form))
    assert hidden == {"status": "draft", "o": "2"}


async def test_enum_filter_links_mark_the_active_value(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/?status=draft&q=a")
    active = re.findall(r'<a href="([^"]*)" class="active" aria-current="true">([^<]*)</a>', page.text)
    assert [(label, _query(unescape(link))) for link, label in active] == [
        ("draft", {"status": ["draft"], "q": ["a"]})
    ]
    links = {label: _query(unescape(link)) for link, label in re.findall(r'<a href="([^"]*)"[^>]*>(All|published)</a>', page.text)}
    assert links == {"All": {"q": ["a"]}, "published": {"status": ["published"], "q": ["a"]}}


async def test_bool_filter_links(logged_in):
    page = await logged_in.get("/dev-admin/m/models.Account/?is_active=1")
    assert re.search(r'class="active" aria-current="true">Yes</a>', page.text)
    labels = re.findall(r'<a href="[^"]*is_superuser=([01])[^"]*"[^>]*>(Yes|No)</a>', page.text)
    assert ("1", "Yes") in labels and ("0", "No") in labels


async def test_simple_filter_links_come_from_lookups(make_logged_in, books):
    class Cheap(SimpleFilter):
        title = "Price"
        parameter = "price_band"

        def lookups(self, request):
            return [("cheap", "Under 10"), ("dear", "10 and over")]

        def filters(self, value):
            return [Filter("price", "in", [Decimal("9.99")])] if value == "cheap" else []

    class FilteredBookAdmin(ModelAdmin):
        list_filter = [Cheap]

    client = make_logged_in(overrides={"models.Book": FilteredBookAdmin})
    page = await client.get("/dev-admin/m/models.Book/?price_band=cheap")
    assert "Price" in page.text and "Hadji Murat" in page.text and "War and Peace" not in page.text
    assert re.search(r'class="active" aria-current="true">Under 10</a>', page.text)
    assert "10 and over" in page.text


async def test_fk_filter_shows_the_value_and_a_clear_link(make_logged_in, books):
    class AuthorFilterAdmin(ModelAdmin):
        list_filter = ["author", "status"]

    client = make_logged_in(overrides={"models.Book": AuthorFilterAdmin})
    author_id = books[2].author_id
    page = await client.get(f"/dev-admin/m/models.Book/?author={author_id}&status=published&o=2")
    assert "Crime and Punishment" in page.text and "War and Peace" not in page.text
    clear = re.search(r'<a href="([^"]*)"[^>]*>Clear</a>', page.text)
    assert _query(unescape(clear[1])) == {"status": ["published"], "o": ["2"]}
    plain = await client.get("/dev-admin/m/models.Book/")
    assert "Clear</a>" not in plain.text


async def test_sort_links_preserve_search_and_filters_and_reset_the_page(make_logged_in, author_with_30_books):
    class PagedBookAdmin(BookAdmin):
        list_per_page = 5

    client = make_logged_in(overrides={"models.Book": PagedBookAdmin})
    page = await client.get("/dev-admin/m/models.Book/?q=book&status=draft&p=2")
    assert page.status_code == 200
    assert _query(_sort_link(page.text, "Title")) == {"q": ["book"], "status": ["draft"], "o": ["2"]}
    assert _query(_sort_link(page.text, "Id")) == {"q": ["book"], "status": ["draft"], "o": ["1"]}


async def test_sort_link_flips_the_current_column(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/?o=2")
    assert _query(_sort_link(page.text, "Title")) == {"o": ["-2"]}
    assert _sorted_columns(page.text) == [("Title", "ascending", "asc")]
    flipped = await logged_in.get("/dev-admin/m/models.Book/?o=-2")
    assert _query(_sort_link(flipped.text, "Title")) == {"o": ["2"]}
    assert _sorted_columns(flipped.text) == [("Title", "descending", "desc")]
    titles = re.findall(r">(War and Peace|The Idiot|Hadji Murat|Crime and Punishment|Anna Karenina)<", flipped.text)
    assert titles == sorted(titles, reverse=True)


async def test_default_ordering_is_shown_on_its_column(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert _query(_sort_link(page.text, "Id")) == {"o": ["1"]}
    assert _sorted_columns(page.text) == [("Id", "descending", "desc")]


async def test_unsortable_column_has_no_sort_link(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert re.search(r'<th[^>]*>\s*Cheap\s*</th>', page.text)


async def test_pagination_with_an_exact_count(make_logged_in, author_with_30_books):
    class PagedBookAdmin(BookAdmin):
        list_per_page = 2

    client = make_logged_in(overrides={"models.Book": PagedBookAdmin})
    page = await client.get("/dev-admin/m/models.Book/?p=8&q=book")
    nav = re.search(r'<nav class="pagination".*?</nav>', page.text, re.S)[0]
    numbers = [_query(unescape(link)).get("p", ["1"])[0] for link in re.findall(r'href="([^"]*)"', nav)]
    assert "30 rows" in nav and 'aria-current="page">8<' in nav
    assert numbers == ["7", "1", "6", "7", "9", "10", "15", "9"]
    assert all(_query(unescape(link))["q"] == ["book"] for link in re.findall(r'href="([^"]*)"', nav))


async def test_first_page_has_no_previous_link(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    nav = re.search(r'<nav class="pagination".*?</nav>', page.text, re.S)[0]
    assert 'rel="prev"' not in nav and 'rel="next"' not in nav and "5 rows" in nav


async def test_pagination_in_about_mode(make_logged_in, author_with_30_books, adapter, monkeypatch):
    async def estimate(model):
        return 240_000

    monkeypatch.setattr(adapter, "estimate_count", estimate)

    class PagedBookAdmin(BookAdmin):
        list_per_page = 10

    client = make_logged_in(overrides={"models.Book": PagedBookAdmin})
    page = await client.get("/dev-admin/m/models.Book/?p=2")
    nav = re.search(r'<nav class="pagination".*?</nav>', page.text, re.S)[0]
    assert "about 240 000 rows" in nav and 'aria-current="page"' not in nav
    assert 'rel="prev"' in nav and 'rel="next"' in nav


def _request(root_path: str) -> Request:
    return Request({"type": "http", "method": "GET", "path": root_path + "/", "root_path": root_path, "headers": []})


def test_url_quotes_every_segment():
    request = _request("/dev-admin")
    assert url(request) == "/dev-admin/"
    assert url(request, "m", "models.Book", "") == "/dev-admin/m/models.Book/"
    assert url(request, "m", "kinds.Thing", "a/b c?d", "") == "/dev-admin/m/kinds.Thing/a%2Fb%20c%3Fd/"
    assert url(request, "m", "models.Book", "", q="a&b", p=None, o="-2") == "/dev-admin/m/models.Book/?q=a%26b&o=-2"
    assert url(request, "x", **{"request": "1"}) == "/dev-admin/x?request=1"
    assert url(_request(""), "login") == "/login"
    segments = urlsplit(url(request, "m", "kinds.Thing", "a/b c?d", "")).path.split("/")
    assert [unquote(segment) for segment in segments] == ["", "dev-admin", "m", "kinds.Thing", "a/b c?d", ""]


async def test_panel_honours_another_mount_path(make_client, superuser, books):
    client = make_client(mount="/x/admin")
    first = await client.get("/x/admin/m/models.Book/")
    assert first.headers["location"] == "/x/admin/login?next=%2Fx%2Fadmin%2Fm%2Fmodels.Book%2F"
    form = await client.get("/x/admin/login")
    assert 'action="/x/admin/login"' in form.text and "/x/admin/static/devadmin.css" in form.text
    response = await login(client, "root@b.uz", "pw", next="/x/admin/m/models.Book/")
    assert response.headers["location"] == "/x/admin/m/models.Book/"
    assert any("Path=/x/admin" in header for header in _cookie_headers(response))
    page = await client.get("/x/admin/")
    assert "/x/admin/m/models.Book/" in _links(page.text) and "/dev-admin" not in page.text
    other = make_client(mount="/x/admin")
    assert (await login(other, "root@b.uz", "pw", next="/dev-admin/")).headers["location"] == "/x/admin/"


async def test_static_files_are_public_and_traversal_is_refused(client):
    css = await client.get("/dev-admin/static/devadmin.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    assert (await client.get("/dev-admin/static/htmx.min.js")).status_code == 200


async def test_pages_have_no_inline_script_style_or_handlers(client, logged_in, books, superuser):
    pages = [
        await client.get("/dev-admin/login"),
        await logged_in.get("/dev-admin/"),
        await logged_in.get("/dev-admin/m/models.Book/?status=draft"),
        await logged_in.get("/dev-admin/m/models.Nope/"),
    ]
    for page in pages:
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page.text)
        assert not re.search(r"\sstyle=", page.text)
        assert not re.search(r"\son[a-z]+=", page.text)
        assert '<meta name="htmx-config"' in page.text


async def test_logged_in_pages_carry_the_csrf_token_for_htmx(logged_in):
    page = await logged_in.get("/dev-admin/")
    token = csrf_of(logged_in)
    assert f'<meta name="csrf-token" content="{token}">' in page.text
    assert f'data-csrf-token="{token}"' in page.text


async def test_list_page_of_every_test_model_renders(logged_in, books):
    for key in ["models.Account", "models.Author", "models.Book", "models.Publisher", "models.Review", "models.Tag"]:
        assert (await logged_in.get(f"/dev-admin/m/{key}/")).status_code == 200, key


async def test_redirect_with_trailing_slash_missing_stays_in_the_panel(logged_in):
    response = await logged_in.get("/dev-admin/m/models.Book")
    assert response.status_code in (307, 308) and urlsplit(response.headers["location"]).path == "/dev-admin/m/models.Book/"


async def test_records_from_list_query_use_status_enum(logged_in, author):
    await Book.create(title="Enum", isbn="e-1", price=1, status=Status.published, author=author)
    page = await logged_in.get("/dev-admin/m/models.Book/?status=published")
    assert "Enum" in page.text


async def test_author_list_uses_default_columns(logged_in, author):
    await Author.create(name="Second")
    page = await logged_in.get("/dev-admin/m/models.Author/?q=1")
    assert "Leo Tolstoy" in page.text and "Second" not in page.text


class RawResponse:
    def __init__(self, messages: list[dict]) -> None:
        start = next((m for m in messages if m["type"] == "http.response.start"), None)
        self.messages = messages
        self.status = start["status"] if start else None
        self.headers = [(k.decode().lower(), v.decode()) for k, v in start["headers"]] if start else []
        self.body = b"".join(m.get("body", b"") for m in messages if m["type"] == "http.response.body")

    def header(self, name: str) -> str | None:
        return next((value for key, value in self.headers if key == name), None)


async def raw(client, method, path, *, headers=(), chunks=(b"",), signed_in=False, disconnect=False):
    pending = list(chunks)
    consumed = []

    async def receive():
        if disconnect or not pending:
            return {"type": "http.disconnect"}
        chunk = pending.pop(0)
        consumed.append(chunk)
        return {"type": "http.request", "body": chunk, "more_body": bool(pending)}

    sent = []

    async def send(message):
        sent.append(message)

    header_list = [(b"host", b"testserver")]
    header_list += [(name.lower().encode(), value.encode()) for name, value in headers]
    if signed_in:
        header_list.append((b"cookie", f"{SESSION_COOKIE}={client.cookies.get(SESSION_COOKIE)}".encode()))
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": header_list,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    await client.asgi_app(scope, receive, send)
    response = RawResponse(sent)
    response.consumed = len(consumed)
    return response


def _panel_app(client):
    return next(route.app for route in client.asgi_app.routes if getattr(route, "path", None) == client.mount)


def _secured(headers) -> bool:
    return all(headers.get(name) == value for name, value in SECURITY_HEADERS.items())


async def _websocket(client, path, signed_in):
    headers = [(b"host", b"testserver")]
    if signed_in:
        headers.append((b"cookie", f"{SESSION_COOKIE}={client.cookies.get(SESSION_COOKIE)}".encode()))
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
        "subprotocols": [],
    }
    events = [{"type": "websocket.connect"}]
    sent = []

    async def receive():
        return events.pop(0) if events else {"type": "websocket.disconnect", "code": 1000}

    async def send(message):
        sent.append(message)

    await client.asgi_app(scope, receive, send)
    return sent


async def test_websocket_routes_added_later_are_refused(logged_in):
    reached = []

    @_panel_app(logged_in).websocket("/ws")
    async def echo(websocket):
        reached.append(True)
        await websocket.accept()
        await websocket.close()

    for signed_in in (False, True):
        sent = await _websocket(logged_in, "/dev-admin/ws", signed_in)
        assert sent == [{"type": "websocket.close", "code": 1008, "reason": ""}]
    assert reached == []


async def test_unknown_scope_types_are_not_passed_on(client):
    sent = []

    async def receive():
        return {"type": "custom.event"}

    async def send(message):
        sent.append(message)

    await _panel_app(client)({"type": "custom", "asgi": {"version": "3.0"}}, receive, send)
    assert sent == []


async def test_http_route_added_later_is_guarded_and_gets_the_parsed_form(logged_in):
    from starlette.responses import JSONResponse

    @_panel_app(logged_in).post("/probe")
    async def probe(request: Request):
        state = request.scope["state"]
        return JSONResponse({"keys": sorted(state), "name": request.state.devadmin.form.get("name")})

    response = await post_form(logged_in, "/dev-admin/probe", {"name": "x"})
    assert response.json() == {"keys": ["devadmin"], "name": "x"}
    logged_in.cookies.delete(SESSION_COOKIE)
    assert (await logged_in.post("/dev-admin/probe", data={"name": "x"})).status_code == 403


async def test_json_post_needs_the_header_token(logged_in):
    body = b'{"a": 1}'
    json = [("content-type", "application/json")]
    refused = await raw(logged_in, "POST", "/dev-admin/logout", headers=json, chunks=[body], signed_in=True)
    assert refused.status == 403 and _secured(dict(refused.headers))
    token = [*json, ("x-csrf-token", csrf_of(logged_in))]
    passed = await raw(logged_in, "POST", "/dev-admin/logout", headers=token, chunks=[body], signed_in=True)
    assert passed.status == 303 and passed.header("location") == "/dev-admin/login"
    plain = await raw(logged_in, "POST", "/dev-admin/logout", headers=[("content-type", "text/plain")], chunks=[b"_csrf=" + csrf_of(logged_in).encode()], signed_in=True)
    assert plain.status == 403


async def test_body_cap_is_enforced_while_streaming(logged_in):
    megabyte = b"a" * (1024 * 1024)
    response = await raw(
        logged_in,
        "POST",
        "/dev-admin/logout",
        headers=[("content-type", "application/x-www-form-urlencoded")],
        chunks=[megabyte] * 12,
        signed_in=True,
    )
    assert response.status == 413 and response.consumed == 11 and _secured(dict(response.headers))


async def test_public_login_body_is_small_and_urlencoded(client, superuser):
    form = [("content-type", "application/x-www-form-urlencoded")]
    big = await raw(client, "POST", "/dev-admin/login", headers=form, chunks=[b"a" * (64 * 1024 + 1)])
    assert big.status == 413 and big.consumed == 1 and _secured(dict(big.headers))
    fits = await raw(client, "POST", "/dev-admin/login", headers=form, chunks=[b"a" * (64 * 1024)])
    assert fits.status == 403
    for content_type in ("application/json", "multipart/form-data; boundary=x", "text/plain"):
        response = await raw(client, "POST", "/dev-admin/login", headers=[("content-type", content_type)], chunks=[b"{}"])
        assert response.status == 415 and response.consumed == 0 and _secured(dict(response.headers))
    missing = await raw(client, "POST", "/dev-admin/login", chunks=[b"login=a"])
    assert missing.status == 415
    charset = [("content-type", "application/x-www-form-urlencoded; charset=utf-8")]
    assert (await raw(client, "POST", "/dev-admin/login", headers=charset, chunks=[b"login=a"])).status == 403


@pytest.mark.parametrize("method", ["OPTIONS", "PUT", "DELETE", "PATCH", "POST"])
async def test_anonymous_unsafe_or_options_methods_are_refused(client, method):
    response = await raw(client, method, "/dev-admin/m/models.Book/")
    assert response.status == 403 and response.header("location") is None and _secured(dict(response.headers))


async def test_anonymous_head_is_redirected_raw(client):
    response = await raw(client, "HEAD", "/dev-admin/m/models.Book/")
    assert response.status == 303 and response.header("location").startswith("/dev-admin/login?next=")


@pytest.mark.parametrize(
    "path",
    ["/dev-admin/login/", "/dev-admin//login", "/dev-admin/LOGIN", "/dev-admin/login/../m/models.Book/", "/dev-admin/static"],
)
async def test_lookalikes_of_public_paths_are_not_public(client, path):
    response = await raw(client, "GET", path)
    assert response.status == 303 and response.header("location").startswith("/dev-admin/login?next=")


@pytest.mark.parametrize(
    "path",
    [
        "/dev-admin/static/../app.py",
        "/dev-admin/static/../../../../etc/passwd",
        "/dev-admin/static/./devadmin.css",
        "/dev-admin/static//devadmin.css",
        "/dev-admin/static/../m/models.Book/",
        "/dev-admin/static/",
    ],
)
async def test_static_traversal_is_404(client, logged_in, path):
    for response in (await raw(client, "GET", path), await raw(logged_in, "GET", path, signed_in=True)):
        assert response.status == 404 and _secured(dict(response.headers))


async def test_client_disconnect_while_reading_is_quiet(logged_in, caplog):
    response = await raw(
        logged_in,
        "POST",
        "/dev-admin/logout",
        headers=[("content-type", "application/x-www-form-urlencoded")],
        signed_in=True,
        disconnect=True,
    )
    assert response.messages == []
    assert not [record for record in caplog.records if record.levelname in ("ERROR", "CRITICAL")]


async def test_security_headers_on_400_401_405_429(make_client, logged_in, superuser):
    async def limiter(request, login_value):
        return False

    responses = [
        await logged_in.get("/dev-admin/m/models.Book/?nope=1"),
        await login(make_client(), "root@b.uz", "bad"),
        await logged_in.get("/dev-admin/logout"),
        await login(make_client(login_rate_limiter=limiter), "root@b.uz", "pw"),
    ]
    assert [response.status_code for response in responses] == [400, 401, 405, 429]
    assert all(_secured(response.headers) for response in responses)


async def test_repeated_query_parameter_is_400(logged_in, books):
    response = await logged_in.get("/dev-admin/m/models.Book/?p=1&p=2")
    assert response.status_code == 400 and "&#39;p&#39; is given more than once" in response.text
    assert (await logged_in.get("/dev-admin/m/models.Book/?status=draft&q=a")).status_code == 200


async def test_view_permissions_are_asked_once_per_page(make_logged_in):
    calls = []

    class CountingTagAdmin(ModelAdmin):
        def has_view_permission(self, request, obj=None):
            calls.append(request)
            return True

    client = make_logged_in(overrides={"models.Tag": CountingTagAdmin})
    assert (await client.get("/dev-admin/")).status_code == 200
    assert len(calls) == 1
    calls.clear()
    assert (await client.get("/dev-admin/m/models.Tag/")).status_code == 200
    assert len(calls) == 2


def test_second_panel_leaves_the_history_proxy_alone(make_config, caplog):
    first = create_admin(make_config())
    assert devadmin.history.bound() is first.state.devadmin.history and not caplog.records
    second = create_admin(make_config())
    assert devadmin.history.bound() is first.state.devadmin.history
    [record] = caplog.records
    assert record.levelname == "WARNING" and record.name == "devadmin"
    assert record.getMessage().startswith("devadmin.history is already bound and stays as it is;")
    assert "admin.state.devadmin.history" in record.getMessage()
    assert second.state.devadmin.history is not first.state.devadmin.history


def test_same_config_keeps_the_first_binding_quietly(make_config, caplog):
    config = make_config()
    first = create_admin(config)
    again = create_admin(config)
    assert devadmin.history.bound() is first.state.devadmin.history
    assert again.state.devadmin.history is not first.state.devadmin.history and not caplog.records


def test_history_bound_by_the_host_stays_bound(make_config, history, caplog):
    devadmin.history.bind(history)
    create_admin(make_config())
    assert devadmin.history.bound() is history
    [record] = caplog.records
    assert record.getMessage().startswith("devadmin.history is already bound and stays as it is;")
    assert "first panel" not in record.getMessage()


async def test_panel_pages_do_not_use_the_history_proxy(make_client, superuser, adapter):
    client = make_client()
    devadmin.history.bind(None)
    assert (await login(client, "root@b.uz", "pw")).status_code == 303
    assert [entry.kind for entry in await adapter.history.recent(0, 10)] == ["login"]


async def test_htmx_is_configured_before_it_loads(logged_in):
    import json

    page = (await logged_in.get("/dev-admin/")).text
    meta = re.search(r"<meta name=\"htmx-config\" content='([^']*)'>", page)
    config = json.loads(meta[1])
    assert config["includeIndicatorStyles"] is False and config["allowEval"] is False
    assert config["allowScriptTags"] is False and "style" not in config["attributesToSettle"]
    assert meta.start() < page.index('<script src="/dev-admin/static/htmx.min.js?v=')
    assert not re.search(r"hx-on|hx-vals|hx-trigger|js:", page)


class _ManySearchedBookAdmin(ModelAdmin):
    search_fields = ["=id", "^isbn", "title", "author__name"]


class _PathSearchedBookAdmin(ModelAdmin):
    search_fields = ["author__name"]


class _UnsearchedBookAdmin(ModelAdmin):
    search_fields = []


@pytest.mark.parametrize(
    ("overrides", "placeholder"),
    [
        (None, "Search by id, isbn, title"),
        ({"models.Book": ModelAdmin}, "Search by id, isbn"),
        ({"models.Book": _ManySearchedBookAdmin}, "Search by id, isbn, title, …"),
        ({"models.Book": _PathSearchedBookAdmin}, "Search by author name"),
    ],
    ids=["declared", "default", "long", "path"],
)
async def test_the_search_box_says_what_is_searched(make_logged_in, books, overrides, placeholder):
    client = make_logged_in(overrides=overrides)
    page = await client.get("/dev-admin/m/models.Book/")
    assert f'placeholder="{placeholder}"' in page.text


async def test_a_model_without_search_fields_has_no_search_box(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": _UnsearchedBookAdmin})
    page = await client.get("/dev-admin/m/models.Book/")
    assert 'type="search" name="q"' not in page.text and "Search by" not in page.text


def _nav(*labels: str) -> list[SimpleNamespace]:
    return [SimpleNamespace(label=label, label_plural=label) for label in labels]


def _labels(groups) -> list[tuple[str, list[str]]]:
    return [(name, [admin.label_plural for admin in admins]) for name, admins in groups]


def test_nav_groups_keeps_fewer_than_four_groups():
    groups = [("A", _nav("beta")), ("B", _nav("Alpha")), ("C", _nav("gamma"))]
    assert nav_groups(groups) is groups


def test_nav_groups_keeps_groups_when_at_most_half_hold_one_model():
    groups = [("A", _nav("beta")), ("B", _nav("Alpha")), ("C", _nav("x", "y")), ("D", _nav("z", "w"))]
    assert nav_groups(groups) is groups


def test_nav_groups_merges_mostly_single_model_groups_sorted_by_label_ignoring_case():
    groups = [("A", _nav("gamma")), ("B", _nav("Delta")), ("C", _nav("beta", "Epsilon")), ("D", _nav("Alpha"))]
    assert _labels(nav_groups(groups)) == [("", ["Alpha", "beta", "Delta", "Epsilon", "gamma"])]


def _sidebar(html: str) -> str:
    return re.search(r'<nav class="sidebar".*?</nav>', html, re.S)[0]


def _sidebar_links(html: str) -> list[str]:
    return [unescape(label) for label in re.findall(r'<span class="nav-label">([^<]*)</span>', _sidebar(html))]


async def test_a_mostly_single_model_sidebar_is_one_list_without_headings(make_logged_in):
    plain = await make_logged_in().get("/dev-admin/m/models.Book/")
    assert "<h2>Models</h2>" in _sidebar(plain.text)
    client = make_logged_in(groups={"Shop": ["models.Book"], "People": ["models.Author"], "Labels": ["models.Tag"]})
    page = await client.get("/dev-admin/m/models.Book/")
    assert page.status_code == 200 and "<h2" not in _sidebar(page.text)
    assert _sidebar_links(page.text) == ["Accounts", "Authors", "Books", "Publishers", "Reviews", "Tags"]


async def test_the_home_page_lists_the_models_once_without_a_sidebar(make_logged_in):
    home = await make_logged_in(read_only_models=["models.Review"]).get("/dev-admin/")
    assert home.status_code == 200 and '<nav class="sidebar"' not in home.text
    assert home.text.count('href="/dev-admin/m/models.Author/"') == 2
    assert 'class="row-action add" href="/dev-admin/m/models.Author/add"' in home.text
    assert 'class="row-action view" href="/dev-admin/m/models.Review/"' in home.text
    assert "/dev-admin/m/models.Review/add" not in home.text


async def test_the_home_page_shows_recent_actions(logged_in, book):
    path = f"/dev-admin/m/models.Book/{book.id}/"
    empty = await logged_in.get("/dev-admin/")
    assert "Nothing has been changed through the panel yet." in empty.text
    form = {"title": "Renamed", "isbn": book.isbn, "price": "9.50", "status": "draft", "author": str(book.author_id)}
    saved = await post_form(logged_in, path, form)
    assert saved.status_code == 303
    home = await logged_in.get("/dev-admin/")
    assert f'<a href="{path}history">Renamed</a>' in home.text and 'class="recent-line op-update"' in home.text


def _current_links(html: str) -> list[str]:
    return re.findall(r'<a href="([^"]*)"[^>]*aria-current="page"', _sidebar(html))


async def test_the_sidebar_marks_the_model_being_viewed(logged_in, book):
    paths = [
        "/dev-admin/m/models.Book/",
        "/dev-admin/m/models.Book/add",
        f"/dev-admin/m/models.Book/{book.id}/",
        f"/dev-admin/m/models.Book/{book.id}/delete",
        f"/dev-admin/m/models.Book/{book.id}/history",
    ]
    for path in paths:
        page = await logged_in.get(path)
        assert page.status_code == 200, path
        assert _current_links(page.text) == ["/dev-admin/m/models.Book/"], path
    author_page = await logged_in.get("/dev-admin/m/models.Author/")
    assert _current_links(author_page.text) == ["/dev-admin/m/models.Author/"]


def _empty_text(html: str) -> str:
    return re.search(r'<td class="empty"[^>]*>([^<]*)</td>', html)[1]


async def test_an_empty_table_says_so(logged_in):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert _empty_text(page.text) == "This table is empty."


@pytest.mark.parametrize("query", ["q=nothing-like-this", "status=published", "q=old&status=published"])
async def test_a_search_or_filter_without_rows_says_nothing_matches(logged_in, book, query):
    page = await logged_in.get(f"/dev-admin/m/models.Book/?{query}")
    assert page.status_code == 200 and _empty_text(page.text) == "No rows match."


async def test_a_table_with_rows_has_no_empty_state(logged_in, books):
    page = await logged_in.get("/dev-admin/m/models.Book/")
    assert '<td class="empty"' not in page.text


async def test_pagination_links_read_previous_and_next(make_logged_in, author_with_30_books):
    class PagedBookAdmin(BookAdmin):
        list_per_page = 10

    client = make_logged_in(overrides={"models.Book": PagedBookAdmin})

    async def nav(page_number: int) -> str:
        page = await client.get(f"/dev-admin/m/models.Book/?p={page_number}")
        return re.search(r'<nav class="pagination".*?</nav>', page.text, re.S)[0]

    first, middle, last = await nav(1), await nav(2), await nav(3)
    assert '<span class="disabled">Previous</span>' in first and re.search(r'rel="next">Next</a>', first)
    assert re.search(r'rel="prev">Previous</a>', middle) and re.search(r'rel="next">Next</a>', middle)
    assert re.search(r'rel="prev">Previous</a>', last) and '<span class="disabled">Next</span>' in last


async def test_a_sorted_empty_table_is_still_called_empty(logged_in):
    page = await logged_in.get("/dev-admin/m/models.Book/?o=1")
    assert page.status_code == 200 and _empty_text(page.text) == "This table is empty."


class LabelledBookAdmin(BookAdmin):
    label = "Volume"
    label_plural = "Shelf volumes"


async def test_labels_name_the_model_on_every_page(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": LabelledBookAdmin})
    home = unescape((await client.get("/dev-admin/")).text)
    assert ">Shelf volumes</a>" in home and ">Books<" not in home
    listing = unescape((await client.get("/dev-admin/m/models.Book/")).text)
    assert "<title>Shelf volumes · devadmin</title>" in listing
    assert '<span class="nav-label">Shelf volumes</span>' in listing
    assert "<span>Shelf volumes</span></nav>" in listing and "<h1>Shelf volumes" in listing
    assert ">Add volume</a>" in listing and 'aria-label="Search shelf volumes"' in listing
    assert '<option value="delete_selected">Delete selected shelf volumes</option>' in listing
    change = unescape((await client.get(f"/dev-admin/m/models.Book/{book.id}/")).text)
    assert "<h1>Change volume" in change and '/m/models.Book/">Shelf volumes</a>' in change
    assert "<h1>Add volume" in unescape((await client.get("/dev-admin/m/models.Book/add")).text)
    saved = await post_form(client, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "title": "New"})
    page = unescape((await client.get(saved.headers["location"])).text)
    assert '<p class="flash" role="status">Volume "New" was changed.</p>' in page
    delete = unescape((await client.get(f"/dev-admin/m/models.Book/{book.id}/delete")).text)
    assert "<h1>Delete volume</h1>" in delete and 'delete the volume "New"?' in delete
    history = unescape((await client.get(f"/dev-admin/m/models.Book/{book.id}/history")).text)
    assert "History of volume New" in history and "Open this volume" in history
    recent = unescape((await client.get("/dev-admin/history")).text)
    assert '<span class="model">Volume</span>' in recent
    home = unescape((await client.get("/dev-admin/")).text)
    assert '<span class="model">Volume</span>' in home


async def test_a_plural_label_shows_in_the_related_rows_of_a_delete(make_logged_in, author_with_books_and_reviews):
    client = make_logged_in(overrides={"models.Book": LabelledBookAdmin})
    page = unescape((await client.get(f"/dev-admin/m/models.Author/{author_with_books_and_reviews.id}/delete")).text)
    assert "<h3>Shelf volumes (3)</h3>" in page


async def test_a_list_with_date_times_names_the_display_zone(make_kinds_logged_in):
    class GadgetAdmin(ModelAdmin):
        list_display = ["code", "happened_at"]

    client = make_kinds_logged_in(overrides={"kinds.Gadget": GadgetAdmin}, timezone="Asia/Tashkent")
    await Gadget.create(code="g", happened_at=datetime(2026, 12, 1, 22, 5, tzinfo=UTC))
    page = await client.get("/dev-admin/m/kinds.Gadget/")
    assert "<td>2026-12-02 03:05</td>" in page.text
    assert '<p class="zone-note">Date-times are in Asia/Tashkent.</p>' in page.text
    plain = await client.get("/dev-admin/m/models.Book/")
    assert "zone-note" not in plain.text


def test_merged_groups_keep_a_model_before_the_models_named_after_it():
    def admin(name):
        return SimpleNamespace(label=model_label(name), label_plural=plural_label(model_label(name)))

    groups = [("A", [admin("OrderItem")]), ("B", [admin("Order")]), ("C", [admin("Address")]), ("D", [admin("OrderLine")])]
    assert [item.label for item in nav_groups(groups)[0][1]] == ["Address", "Order", "Order item", "Order line"]


async def test_pages_carry_the_version_of_the_static_files(logged_in):
    client = logged_in
    page = await client.get("/dev-admin/")
    version = re.search(r'<meta name="devadmin-assets" content="([0-9a-f]{16})">', page.text).group(1)
    for name in ("devadmin.css", "htmx.min.js", "devadmin.js", "autocomplete.js"):
        assert f'/dev-admin/static/{name}?v={version}"' in page.text
        assert (await client.get(f"/dev-admin/static/{name}?v={version}")).status_code == 200


def test_the_script_reloads_a_tab_whose_static_files_are_stale():
    script = (resources.files("devadmin.web") / "static" / "devadmin.js").read_text()
    handler = script.split('"htmx:beforeSwap"', 1)[1].split("document.addEventListener", 1)[0]
    assert 'meta name="devadmin-assets"' in handler and 'verb !== "get"' in handler
    assert "shouldSwap = false" in handler and "window.location.assign" in handler


async def test_a_search_above_the_count_threshold_shows_more_than_n_rows(make_logged_in, author_with_30_books, count_queries):
    class PagedBookAdmin(BookAdmin):
        list_per_page = 10
        search_fields = ["title"]

    client = make_logged_in(overrides={"models.Book": PagedBookAdmin}, exact_count_threshold=12)
    with count_queries() as counter:
        page = await client.get("/dev-admin/m/models.Book/?q=book&p=2")
    nav = re.search(r'<nav class="pagination".*?</nav>', page.text, re.S)[0]
    assert "more than 12 rows" in nav and 'aria-current="page"' not in nav
    assert 'rel="prev"' in nav and 'rel="next"' in nav
    assert any("LIMIT" in statement.upper() and "COUNT" in statement.upper() for statement in counter.statements)
    exact = await make_logged_in(overrides={"models.Book": PagedBookAdmin}, exact_count_threshold=30).get("/dev-admin/m/models.Book/?q=book")
    assert "30 rows" in exact.text


def test_page_links_stop_at_the_last_page_that_can_be_opened():
    from devadmin.web.views_list import page_numbers

    assert page_numbers(1, 50_000, 201) == [1, 2, 3, None, 201]
    assert page_numbers(200, 50_000, 201) == [1, None, 198, 199, 200, 201]
    assert page_numbers(1, 3, 201) == [1, 2, 3]


async def test_the_last_page_that_can_be_opened_has_no_next_link(make_logged_in, author_with_30_books, adapter, monkeypatch):
    async def estimate(model):
        return 240_000

    monkeypatch.setattr(adapter, "estimate_count", estimate)

    class PagedBookAdmin(BookAdmin):
        list_per_page = 10

    client = make_logged_in(overrides={"models.Book": PagedBookAdmin})
    page = await client.get("/dev-admin/m/models.Book/?p=1001")
    nav = re.search(r'<nav class="pagination".*?</nav>', page.text, re.S)
    assert page.status_code == 200 and (nav is None or 'rel="next"' not in nav[0])
    deeper = await client.get("/dev-admin/m/models.Book/?p=1002")
    assert deeper.status_code == 400 and "narrow the search or the filters" in deeper.text
