import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import pytest
from starlette.exceptions import HTTPException
from tortoise import connections
from tortoise.backends.base.client import BaseDBAsyncClient, TransactionalDBClient
from tortoise.exceptions import IntegrityError, OperationalError

from devadmin import ModelAdmin
from tests.app.admin import BookAdmin
from tests.app.kinds import CharKey, Gadget, SmallKey, Sticker
from tests.app.models import Account, Author, Book, Publisher, Review
from tests.conftest import csrf_of, form_of, post_form

BOOK = "/dev-admin/m/models.Book"
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
}
_WRITES = re.compile(r"\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
_SERVICE_CALLS: list[tuple[str, bool]] = []
_COLUMNS = {"author": "author_id", "publisher": "publisher_id"}


def _in_transaction() -> bool:
    return isinstance(connections.get("default"), TransactionalDBClient)


async def _service_write(obj, data, is_new):
    values = {_COLUMNS.get(name, name): value for name, value in data.items()}
    if is_new:
        return await Book.create(**values)
    if values:
        await Book.filter(id=obj.id).update(**values)
    return obj


class ServiceBackedBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        assert not _in_transaction()
        _SERVICE_CALLS.append(("service", is_new))
        return await _service_write(obj, data, is_new)


class TransactionalBookAdmin(BookAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        assert _in_transaction()
        _SERVICE_CALLS.append(("transactional", is_new))
        return await _service_write(obj, data, is_new)


class FailingServiceBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        raise RuntimeError("payment <gateway> is down\nTraceback detail that must not be shown")


class NoneReturningBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        await _service_write(obj, data, is_new)
        return None


class _FormReader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.fields: dict[str, str] = {}
        self.disabled: list[str] = []
        self.inside = False
        self.textarea: str | None = None
        self.select: str | None = None
        self.select_first: str | None = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "form" and values.get("method") == "post" and "logout" not in (values.get("class") or ""):
            self.inside = True
            return
        if not self.inside:
            return
        name = values.get("name")
        if "disabled" in values and tag in ("input", "select", "textarea", "button"):
            self.disabled.append(name or tag)
        if tag == "input" and name:
            kind = values.get("type", "text")
            if kind == "checkbox":
                if "checked" in values:
                    self._put(name, values.get("value") or "on")
            elif kind not in ("submit", "button"):
                self._put(name, values.get("value") or "")
        elif tag == "textarea" and name:
            self.textarea = name
            self.fields[name] = ""
        elif tag == "select" and name:
            self.select, self.select_first = name, None
        elif tag == "option" and self.select is not None:
            value = values.get("value") or ""
            if self.select_first is None:
                self.select_first = value
                self.fields.setdefault(self.select, value)
            if "selected" in values:
                self.fields[self.select] = value

    def _put(self, name, value):
        if name not in self.fields:
            self.fields[name] = value
        elif isinstance(self.fields[name], list):
            self.fields[name].append(value)
        else:
            self.fields[name] = [self.fields[name], value]

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
        elif tag == "textarea" and self.textarea is not None:
            text = self.fields[self.textarea]
            self.fields[self.textarea] = text[1:] if text.startswith("\n") else text
            self.textarea = None
        elif tag == "select":
            self.select = None

    def handle_data(self, data):
        if self.textarea is not None:
            self.fields[self.textarea] += data


def rendered_form(page) -> dict[str, str]:
    reader = _FormReader()
    reader.feed(page.text)
    assert not reader.disabled, reader.disabled
    reader.fields.pop("_csrf", None)
    return reader.fields


async def _history(adapter, key, pk):
    return await adapter.history.object_history(key, str(pk), 0, 10)


def _location(response) -> str:
    return response.headers["location"]


# The brief's tests


async def test_change_writes_data_and_history_together(logged_in, book, adapter):
    response = await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "title": "New"})
    assert response.status_code == 303
    assert (await Book.get(id=book.id)).title == "New"
    entry = (await adapter.history.object_history("models.Book", str(book.id), 0, 10))[0]
    assert entry.kind == "update" and entry.source == "panel" and entry.actor_repr == "root@b.uz"
    assert entry.changes[0].changes == {"title": {"old": "Old", "new": "New"}}


async def test_saving_without_changes_writes_no_history(logged_in, book, adapter):
    await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", form_of(book))
    assert await adapter.history.object_history("models.Book", str(book.id), 0, 10) == []


async def test_add_records_a_create(logged_in, author, adapter):
    response = await post_form(logged_in, "/dev-admin/m/models.Book/add", {"title": "T", "isbn": "7", "price": "1", "status": "draft", "author": str(author.id)})
    book = await Book.get(isbn="7")
    entry = (await adapter.history.object_history("models.Book", str(book.id), 0, 10))[0]
    assert entry.kind == "create" and entry.changes[0].changes["title"] == {"old": None, "new": "T"}


async def test_integrity_error_changes_nothing(logged_in, book, other_book, adapter):
    response = await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "isbn": other_book.isbn})
    assert response.status_code == 400 and "The database rejected this change" in response.text
    assert await adapter.history.recent(0, 10) == []


async def test_invalid_input_rerenders_with_the_typed_text(logged_in, book):
    response = await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "price": "abc"})
    assert response.status_code == 400 and "Enter a number." in response.text and 'value="abc"' in response.text


@pytest.mark.parametrize("pk", ["abc", "999999", "1%2F2"])
async def test_bad_pk_is_404_on_get_and_post(logged_in, pk):
    assert (await logged_in.get(f"/dev-admin/m/models.Book/{pk}/")).status_code == 404
    assert (await post_form(logged_in, f"/dev-admin/m/models.Book/{pk}/", {"title": "x"})).status_code == 404


async def test_read_only_model_renders_view_only_and_rejects_post(make_logged_in, review):
    client = make_logged_in(read_only_models=["models.Review"])
    page = await client.get(f"/dev-admin/m/models.Review/{review.id}/")
    assert "Save" not in page.text and "disabled" in page.text
    assert (await post_form(client, f"/dev-admin/m/models.Review/{review.id}/", {"body": "x"})).status_code == 403


async def test_sensitive_fields_never_reach_the_page(logged_in, superuser):
    page = await logged_in.get(f"/dev-admin/m/models.Account/{superuser.id}/")
    assert superuser.password_hash not in page.text and "password_hash" not in page.text


async def test_service_backed_save_is_not_wrapped(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": ServiceBackedBookAdmin})
    await post_form(client, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "title": "Svc"})
    assert (await adapter.history.object_history("models.Book", str(book.id), 0, 10))[0].changes[0].changes["title"]["new"] == "Svc"


async def test_autocomplete(logged_in, many_authors):
    response = await logged_in.get("/dev-admin/m/models.Book/autocomplete?field=author&q=")
    assert len(response.json()["results"]) == 20
    assert (await logged_in.get("/dev-admin/m/models.Book/autocomplete?field=title&q=")).status_code == 404


# The write path


@pytest.fixture
def statements(monkeypatch):
    seen: list[str] = []

    def spy(method):
        async def recorded(self, query, *args, **kwargs):
            seen.append(query)
            return await method(self, query, *args, **kwargs)

        return recorded

    classes = [BaseDBAsyncClient]
    index = 0
    while index < len(classes):
        classes.extend(sub for sub in classes[index].__subclasses__() if sub not in classes)
        index += 1
    for cls in classes:
        for name in ("execute_insert", "execute_many", "execute_query", "execute_query_dict", "execute_script"):
            if name in vars(cls):
                monkeypatch.setattr(cls, name, spy(vars(cls)[name]))
    return seen


async def _broken_history(action, changes):
    raise RuntimeError("history store is down")


async def test_failing_history_insert_on_a_change_is_a_500_and_rolls_the_data_back(
    logged_in, book, adapter, monkeypatch, caplog
):
    monkeypatch.setattr(adapter.history, "insert", _broken_history)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    assert response.status_code == 500 and "history store is down" not in response.text
    assert (await Book.get(id=book.id)).title == "Old"
    monkeypatch.undo()
    assert await adapter.history.recent(0, 10) == []


async def test_failing_history_insert_on_a_create_rolls_the_new_row_back(
    logged_in, author, adapter, monkeypatch, caplog
):
    monkeypatch.setattr(adapter.history, "insert", _broken_history)
    data = {"title": "T", "isbn": "7", "price": "1", "status": "draft", "author": str(author.id)}
    response = await post_form(logged_in, f"{BOOK}/add", data)
    assert response.status_code == 500
    assert await Book.all().count() == 0
    monkeypatch.undo()
    assert await adapter.history.recent(0, 10) == []


async def test_rejected_update_leaves_no_history_and_shows_only_the_first_line(
    logged_in, book, adapter, monkeypatch, caplog
):
    async def broken(obj, data):
        raise IntegrityError("value <out> of range for type integer\nDETAIL: secret internals")

    monkeypatch.setattr(adapter, "update", broken)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Typed <title>"})
    assert response.status_code == 400
    assert "The database rejected this change: value &lt;out&gt; of range for type integer" in response.text
    assert "secret internals" not in response.text and "value <out>" not in response.text
    assert 'value="Typed &lt;title&gt;"' in response.text
    assert await adapter.history.recent(0, 10) == []
    assert any("rejected a change to models.Book" in record.getMessage() for record in caplog.records)


async def test_long_database_message_is_truncated(logged_in, book, adapter, monkeypatch, caplog):
    async def broken(obj, data):
        raise IntegrityError("x" * 500)

    monkeypatch.setattr(adapter, "update", broken)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    assert response.status_code == 400
    assert "x" * 200 in response.text and "x" * 201 not in response.text


@pytest.mark.parametrize(
    "error",
    [KeyError("bug"), AttributeError("a bug"), RuntimeError("a bug"), OperationalError("database is locked")],
)
async def test_errors_that_are_not_write_errors_are_a_500(logged_in, book, adapter, monkeypatch, caplog, error):
    update = adapter.update

    async def broken(obj, data):
        await update(obj, data)
        raise error

    monkeypatch.setattr(adapter, "update", broken)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    assert response.status_code == 500
    assert "rejected" not in response.text and "bug" not in response.text and "locked" not in response.text
    assert (await Book.get(id=book.id)).title == "Old"
    assert await adapter.history.recent(0, 10) == []


async def test_not_null_violations_are_rejected(logged_in, book, author, adapter, monkeypatch, caplog):
    update, create = adapter.update, adapter.create

    async def nulling_update(obj, data):
        return await update(obj, {**data, "title": None})

    async def nulling_create(model, data):
        return await create(model, {**data, "title": None})

    monkeypatch.setattr(adapter, "update", nulling_update)
    monkeypatch.setattr(adapter, "create", nulling_create)
    changed = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "isbn": "new"})
    assert changed.status_code == 400 and "The database rejected this change:" in changed.text
    data = {"title": "T", "isbn": "7", "price": "1", "status": "draft", "author": str(author.id)}
    added = await post_form(logged_in, f"{BOOK}/add", data)
    assert added.status_code == 400 and "The database rejected this change:" in added.text
    stored = await Book.all()
    assert [(item.title, item.isbn) for item in stored] == [("Old", "1")]
    assert await adapter.history.recent(0, 10) == []


async def test_untouched_save_writes_nothing(logged_in, book, adapter, statements):
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    statements.clear()
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", rendered_form(page))
    assert response.status_code == 303
    assert not [sql for sql in statements if _WRITES.match(sql)]
    assert await adapter.history.recent(0, 10) == []
    listing = await logged_in.get(_location(response))
    assert 'Book "Old" was not changed.' in unescape(listing.text)


async def test_changing_one_field_writes_only_that_field(logged_in, book, adapter, monkeypatch):
    received = []
    update = adapter.update

    async def spy(obj, data):
        received.append(dict(data))
        return await update(obj, data)

    monkeypatch.setattr(adapter, "update", spy)
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**rendered_form(page), "price": "3.50"})
    assert received == [{"price": Decimal("3.50")}]
    entry = (await _history(adapter, "models.Book", book.id))[0]
    assert len(entry.changes) == 1 and list(entry.changes[0].changes) == ["price"]


async def test_concurrent_change_between_get_and_post_is_overwritten_by_the_form(logged_in, book, adapter):
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    await Book.filter(id=book.id).update(isbn="changed-elsewhere")
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**rendered_form(page), "title": "Mine"})
    stored = await Book.get(id=book.id)
    assert (stored.title, stored.isbn) == ("Mine", "1")
    changes = (await _history(adapter, "models.Book", book.id))[0].changes[0].changes
    assert changes["isbn"] == {"old": "changed-elsewhere", "new": "1"}


async def test_concurrent_change_during_the_save_survives(logged_in, book, adapter, monkeypatch):
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    atomic = adapter.atomic

    @asynccontextmanager
    async def racing():
        await Book.filter(id=book.id).update(isbn="changed-elsewhere")
        async with atomic() as connection:
            yield connection

    monkeypatch.setattr(adapter, "atomic", racing)
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**rendered_form(page), "title": "Mine"})
    stored = await Book.get(id=book.id)
    assert (stored.title, stored.isbn) == ("Mine", "changed-elsewhere")
    assert (await _history(adapter, "models.Book", book.id))[0].changes[0].changes == {
        "title": {"old": "Old", "new": "Mine"}
    }


async def test_row_deleted_between_get_and_post_is_404(logged_in, book, adapter):
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    await Book.filter(id=book.id).delete()
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**rendered_form(page), "title": "Mine"})
    assert response.status_code == 404
    assert await adapter.history.recent(0, 10) == []


async def test_row_deleted_during_the_save_is_404_and_records_nothing(logged_in, book, adapter, monkeypatch):
    atomic = adapter.atomic

    @asynccontextmanager
    async def racing():
        await Book.filter(id=book.id).delete()
        async with atomic() as connection:
            yield connection

    monkeypatch.setattr(adapter, "atomic", racing)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Mine"})
    assert response.status_code == 404
    assert await adapter.history.recent(0, 10) == [] and await Book.all().count() == 0


async def test_add_page_prefills_defaults_and_creates_as_rendered(logged_in, adapter):
    page = await logged_in.get("/dev-admin/m/models.Account/add")
    assert page.status_code == 200
    form = rendered_form(page)
    assert form["is_active"] == "on" and "is_superuser" not in form
    response = await post_form(logged_in, "/dev-admin/m/models.Account/add", {**form, "email": "new@b.uz"})
    assert response.status_code == 303 and _location(response) == "/dev-admin/m/models.Account/"
    created = await Account.get(email="new@b.uz")
    assert created.is_active is True and created.is_superuser is False and created.password_hash is None
    entry = (await _history(adapter, "models.Account", created.id))[0]
    assert entry.kind == "create" and entry.source == "panel"


async def test_save_buttons_choose_the_redirect(logged_in, author, book):
    data = {"title": "T", "isbn": "71", "price": "1", "status": "draft", "author": str(author.id)}
    another = await post_form(logged_in, f"{BOOK}/add", {**data, "_addanother": "1"})
    assert _location(another) == f"{BOOK}/add"
    carry_on = await post_form(logged_in, f"{BOOK}/add", {**data, "isbn": "72", "_continue": "1"})
    created = await Book.get(isbn="72")
    assert _location(carry_on) == f"{BOOK}/{created.id}/"
    changed = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "X", "_continue": "1"})
    assert _location(changed) == f"{BOOK}/{book.id}/"
    untouched = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(await Book.get(id=book.id)), "_continue": "1"})
    assert _location(untouched) == f"{BOOK}/{book.id}/"
    plain = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Y", "_addanother": "1"})
    assert _location(plain) == f"{BOOK}/"


async def test_flash_is_shown_once_escaped_and_truncated(logged_in, book):
    title = "<b>bold</b> " + "y" * 200
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": title})
    cookie = next(value for value in response.headers.get_list("set-cookie") if value.startswith("devadmin_flash="))
    assert "HttpOnly" in cookie and "SameSite=strict" in cookie and "Path=/dev-admin" in cookie
    assert "Max-Age=120" in cookie and "Secure" not in cookie
    first = await logged_in.get(_location(response))
    expected = f'Book "{title[:99]}…" was changed.'
    assert f'<p class="flash" role="status">{expected.replace("<", "&lt;").replace(">", "&gt;").replace(chr(34), "&#34;")}</p>' in first.text
    assert "<b>bold</b>" not in first.text
    second = await logged_in.get(_location(response))
    assert 'class="flash"' not in second.text


async def test_forged_flash_cookie_is_ignored(logged_in, book):
    logged_in.cookies.set("devadmin_flash", "forged.value", domain="testserver.local", path="/dev-admin")
    page = await logged_in.get(f"{BOOK}/")
    assert page.status_code == 200 and 'class="flash"' not in page.text


# Keys and routing

SPECIAL_KEY = "a/b c%?#é"
CHARKEY = "/dev-admin/m/kinds.CharKey"


async def test_special_character_key_end_to_end(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    created = await post_form(client, f"{CHARKEY}/add", {"code": SPECIAL_KEY, "_continue": "1"})
    encoded = quote(SPECIAL_KEY, safe="")
    assert created.status_code == 303 and _location(created) == f"{CHARKEY}/{encoded}/"
    listing = await client.get(f"{CHARKEY}/")
    assert f'href="{CHARKEY}/{encoded}/"' in listing.text
    page = await client.get(_location(created))
    assert page.status_code == 200 and SPECIAL_KEY in unescape(page.text)
    assert f'href="{CHARKEY}/{encoded}/history"' in page.text
    assert f'href="{CHARKEY}/{encoded}/delete"' in page.text
    assert f'action="{CHARKEY}/{encoded}/"' in page.text
    untouched = await post_form(client, f"{CHARKEY}/{encoded}/", {**rendered_form(page), "_continue": "1"})
    assert _location(untouched) == f"{CHARKEY}/{encoded}/"
    entry = (await _history(adapter, "kinds.CharKey", SPECIAL_KEY))
    assert [item.kind for item in entry] == ["create"]


async def test_foreign_key_to_a_special_character_key(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    owner = await CharKey.create(code=SPECIAL_KEY)
    gadget = await Gadget.create(code="g1")
    path = f"/dev-admin/m/kinds.Gadget/{gadget.id}/"
    page = await client.get(path)
    response = await post_form(client, path, {**rendered_form(page), "owner": SPECIAL_KEY})
    assert response.status_code == 303
    assert (await Gadget.get(id=gadget.id)).owner_id == owner.code
    entry = (await _history(adapter, "kinds.Gadget", gadget.id))[0]
    assert set(entry.changes[0].changes) <= {"owner", "updated_at"} and "owner" in entry.changes[0].changes
    choices = (await client.get("/dev-admin/m/kinds.Gadget/autocomplete?field=owner&q=")).json()["results"]
    assert {"id": SPECIAL_KEY, "text": SPECIAL_KEY} in choices


async def test_keys_named_like_the_literal_routes_are_reachable(make_kinds_logged_in):
    client = make_kinds_logged_in()
    await CharKey.create(code="add")
    page = await client.get(f"{CHARKEY}/add/")
    assert page.status_code == 200 and "Change char key" in page.text
    assert '<p class="object-repr">add</p>' in page.text
    assert "Add char key" in (await client.get(f"{CHARKEY}/add")).text
    assert (await post_form(client, f"{CHARKEY}/autocomplete", {})).status_code == 405
    assert (await post_form(client, f"{CHARKEY}/autocomplete/", {})).status_code == 404


@pytest.mark.parametrize("pk", ["%00", "-1", "1.0", "%201", "9" * 30, "1/2", "", "1/delete/x", "%E2%80%8B"])
async def test_odd_keys_are_404_on_get_and_post(logged_in, book, pk):
    path = f"{BOOK}/{pk}/"
    assert (await logged_in.get(path)).status_code == 404
    assert (await post_form(logged_in, path, {"title": "x"})).status_code == 404
    assert (await Book.get(id=book.id)).title == "Old"


@pytest.mark.parametrize("pk", ["%00", "x" * 11, "%ED%A0%80", "missing"])
async def test_odd_character_keys_are_404(make_kinds_logged_in, pk):
    client = make_kinds_logged_in()
    assert (await client.get(f"{CHARKEY}/{pk}/")).status_code == 404
    assert (await post_form(client, f"{CHARKEY}/{pk}/", {})).status_code == 404


async def test_unknown_actions_and_methods(logged_in, book):
    assert (await logged_in.get(f"{BOOK}/{book.id}/nope")).status_code == 404
    assert (await logged_in.get(f"{BOOK}/{book.id}")).status_code == 404
    assert (await post_form(logged_in, f"{BOOK}/autocomplete", {})).status_code == 405
    assert (await logged_in.get("/dev-admin/m/models.Nope/1/")).status_code == 404
    assert (await logged_in.get("/dev-admin/m/models.Nope/add")).status_code == 404


# Permissions


class ViewOnlyBookAdmin(BookAdmin):
    def has_change_permission(self, request, obj=None):
        return False


class NoAddBookAdmin(BookAdmin):
    def has_add_permission(self, request):
        return False


class LockedBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return obj is None or obj.title != "Hidden"

    def has_change_permission(self, request, obj=None):
        return obj is None or obj.title not in ("Locked", "Hidden")

    def has_delete_permission(self, request, obj=None):
        return obj is None or obj.title != "Locked"


def _posting_controls(page) -> list[str]:
    reader = _FormReader()
    reader.feed(page.text)
    return [name for name in reader.fields if name != "_csrf"]


async def test_view_only_permission_renders_no_inputs_and_rejects_post(make_logged_in, book):
    client = make_logged_in(overrides={"models.Book": ViewOnlyBookAdmin})
    page = await client.get(f"{BOOK}/{book.id}/")
    assert page.status_code == 200 and "View book" in page.text and "Old" in page.text
    assert _posting_controls(page) == [] and "Save" not in page.text
    assert not re.search(r"<(input|select|textarea)\b(?![^>]*\btype=\"(hidden|search)\")", page.text)
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Hacked"})
    assert response.status_code == 403
    assert (await Book.get(id=book.id)).title == "Old"


async def test_add_without_permission_is_404(make_logged_in, author):
    client = make_logged_in(overrides={"models.Book": NoAddBookAdmin})
    assert (await client.get(f"{BOOK}/add")).status_code == 404
    data = {"title": "T", "isbn": "7", "price": "1", "status": "draft", "author": str(author.id)}
    assert (await post_form(client, f"{BOOK}/add", data)).status_code == 404
    assert await Book.all().count() == 0


async def test_permissions_that_depend_on_the_object(make_logged_in, author, adapter):
    client = make_logged_in(overrides={"models.Book": LockedBookAdmin})
    locked = await Book.create(title="Locked", isbn="l", price=1, status="draft", author=author)
    hidden = await Book.create(title="Hidden", isbn="h", price=1, status="draft", author=author)
    free = await Book.create(title="Free", isbn="f", price=1, status="draft", author=author)
    locked_page = await client.get(f"{BOOK}/{locked.id}/")
    assert locked_page.status_code == 200 and _posting_controls(locked_page) == []
    assert "/delete" not in locked_page.text and f"{BOOK}/{locked.id}/history" in locked_page.text
    assert (await post_form(client, f"{BOOK}/{locked.id}/", {**form_of(locked), "title": "X"})).status_code == 403
    assert (await client.get(f"{BOOK}/{hidden.id}/")).status_code == 404
    assert (await post_form(client, f"{BOOK}/{hidden.id}/", {**form_of(hidden), "title": "X"})).status_code == 404
    free_page = await client.get(f"{BOOK}/{free.id}/")
    assert "title" in _posting_controls(free_page) and f"{BOOK}/{free.id}/delete" in free_page.text
    assert (await post_form(client, f"{BOOK}/{free.id}/", {**form_of(free), "title": "X"})).status_code == 303
    assert [book.title for book in await Book.all().order_by("id")] == ["Locked", "Hidden", "X"]
    assert len(await adapter.history.recent(0, 10)) == 1


# Hostile posts


class GuardedBookAdmin(BookAdmin):
    readonly_fields = ["isbn", "tags"]


class NoBioAuthorAdmin(ModelAdmin):
    exclude = ["bio"]


async def test_fields_outside_the_editable_form_are_ignored(make_logged_in, book, author, superuser):
    client = make_logged_in(overrides={"models.Book": GuardedBookAdmin, "models.Author": NoBioAuthorAdmin})
    response = await post_form(
        client, f"{BOOK}/{book.id}/", {**form_of(book), "id": "999", "isbn": "forged", "title": "Ok", "tags": "1"}
    )
    assert response.status_code == 303
    stored = await Book.get(id=book.id)
    assert (stored.id, stored.isbn, stored.title) == (book.id, "1", "Ok")
    await post_form(client, f"/dev-admin/m/models.Author/{author.id}/", {"name": "Leo", "bio": "forged"})
    assert (await Author.get(id=author.id)).bio == "Russian novelist"
    await post_form(
        client,
        f"/dev-admin/m/models.Account/{superuser.id}/",
        {**form_of(superuser), "password_hash": "hash:owned", "api_token": "t", "email": "root@b.uz"},
    )
    account = await Account.get(id=superuser.id)
    assert (account.password_hash, account.api_token) == ("hash:pw", None)


async def test_uploaded_file_named_like_a_field_is_a_field_error(logged_in, book, adapter):
    response = await logged_in.post(
        f"{BOOK}/{book.id}/",
        data={**form_of(book), "_csrf": csrf_of(logged_in)},
        files={"title": ("title.txt", b"New", "text/plain")},
    )
    assert response.status_code == 400 and "Enter a valid value." in response.text
    assert (await Book.get(id=book.id)).title == "Old" and await adapter.history.recent(0, 10) == []


# Database errors


async def test_foreign_key_to_a_missing_row_is_rejected(logged_in, book, adapter, caplog):
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "author": "99999"})
    assert response.status_code == 400 and "The database rejected this change" in response.text
    assert 'value="99999"' in response.text
    assert (await Book.get(id=book.id)).author_id == book.author_id
    assert await adapter.history.recent(0, 10) == []


@pytest.mark.parametrize("key", ["abc", "9" * 30, "1.5"])
async def test_unreadable_foreign_key_is_not_a_valid_choice(logged_in, book, adapter, key):
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "author": key, "title": "New"})
    assert response.status_code == 400 and "Not a valid choice." in response.text
    assert f'value="{key}"' in response.text and 'value="New"' in response.text
    assert (await Book.get(id=book.id)).title == "Old" and await adapter.history.recent(0, 10) == []


async def test_unique_violation_on_add_creates_nothing(logged_in, book, adapter, caplog):
    data = {"title": "Dup", "isbn": book.isbn, "price": "1", "status": "draft", "author": str(book.author_id)}
    response = await post_form(logged_in, f"{BOOK}/add", data)
    assert response.status_code == 400 and "The database rejected this change" in response.text
    assert 'value="Dup"' in response.text
    assert await Book.all().count() == 1 and await adapter.history.recent(0, 10) == []


async def test_only_a_generated_key_cannot_be_created_silently(make_kinds_logged_in, adapter, caplog):
    client = make_kinds_logged_in()
    page = await client.get("/dev-admin/m/kinds.SmallKey/add")
    response = await post_form(client, "/dev-admin/m/kinds.SmallKey/add", rendered_form(page))
    assert response.status_code == 400 and "location" not in response.headers
    assert "This model cannot be created from the panel." in response.text
    assert await SmallKey.all().count() == 0 and await adapter.history.recent(0, 10) == []


# save_model overrides


async def test_service_backed_create_is_recorded_after_the_call(make_logged_in, author, adapter):
    _SERVICE_CALLS.clear()
    client = make_logged_in(overrides={"models.Book": ServiceBackedBookAdmin})
    data = {"title": "Svc", "isbn": "s1", "price": "1", "status": "draft", "author": str(author.id)}
    response = await post_form(client, f"{BOOK}/add", {**data, "_continue": "1"})
    created = await Book.get(isbn="s1")
    assert _SERVICE_CALLS == [("service", True)] and _location(response) == f"{BOOK}/{created.id}/"
    entry = (await _history(adapter, "models.Book", created.id))[0]
    assert entry.kind == "create" and entry.changes[0].changes["title"] == {"old": None, "new": "Svc"}


async def test_service_save_raising_shows_the_error_and_records_nothing(make_logged_in, book, adapter, caplog):
    client = make_logged_in(overrides={"models.Book": FailingServiceBookAdmin})
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    assert response.status_code == 400
    assert "Saving failed: payment &lt;gateway&gt; is down" in response.text
    assert "Traceback detail" not in response.text and 'value="New"' in response.text
    assert await adapter.history.recent(0, 10) == []
    assert any(record.exc_info and "payment" in str(record.exc_info[1]) for record in caplog.records)


async def test_transactional_save_model_is_wrapped_with_its_history(make_logged_in, book, adapter, monkeypatch, caplog):
    _SERVICE_CALLS.clear()
    client = make_logged_in(overrides={"models.Book": TransactionalBookAdmin})
    await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Tx"})
    assert _SERVICE_CALLS == [("transactional", False)]
    assert (await _history(adapter, "models.Book", book.id))[0].changes[0].changes == {"title": {"old": "Old", "new": "Tx"}}

    async def broken(action, changes):
        raise RuntimeError("history store is down")

    monkeypatch.setattr(adapter.history, "insert", broken)
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(await Book.get(id=book.id)), "title": "Lost"})
    assert response.status_code == 500 and (await Book.get(id=book.id)).title == "Tx"


async def test_service_create_returning_none_records_nothing(make_logged_in, author, adapter):
    client = make_logged_in(overrides={"models.Book": NoneReturningBookAdmin})
    data = {"title": "Ghost", "isbn": "g1", "price": "1", "status": "draft", "author": str(author.id), "_continue": "1"}
    response = await post_form(client, f"{BOOK}/add", data)
    assert response.status_code == 303 and _location(response) == f"{BOOK}/"
    assert await Book.filter(isbn="g1").count() == 1 and await adapter.history.recent(0, 10) == []
    listing = await client.get(_location(response))
    assert "save_model returned no object, so no history was recorded." in listing.text


async def test_service_history_failure_after_commit_is_reported(make_logged_in, book, adapter, monkeypatch, caplog):
    client = make_logged_in(overrides={"models.Book": ServiceBackedBookAdmin})

    async def broken(action, changes):
        raise RuntimeError("history store is down")

    monkeypatch.setattr(adapter.history, "insert", broken)
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Kept"})
    assert response.status_code == 303 and (await Book.get(id=book.id)).title == "Kept"
    listing = await client.get(_location(response))
    assert "was changed, but its history entry could not be written." in listing.text


# Autocomplete


class SearchByNameAuthorAdmin(ModelAdmin):
    search_fields = ["name"]


class FilteredAuthorAdmin(ModelAdmin):
    def get_queryset_filters(self, request):
        from devadmin.adapters.base import Filter

        return [Filter("name", "istartswith", "Author 0")]


class HiddenAuthorAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


class NoPublisherBookAdmin(BookAdmin):
    exclude = ["publisher"]


async def _choices(client, query):
    response = await client.get(f"{BOOK}/autocomplete?{query}")
    assert response.status_code == 200, response.status_code
    return response.json()["results"]


async def test_autocomplete_searches_with_the_targets_search_fields(make_logged_in, logged_in, author):
    assert await _choices(logged_in, "field=author&q=Tolstoy") == []
    assert await _choices(logged_in, f"field=author&q={author.id}") == [{"id": str(author.id), "text": "Leo Tolstoy"}]
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Author": SearchByNameAuthorAdmin})
    assert await _choices(client, "field=author&q=tolstoy") == [{"id": str(author.id), "text": "Leo Tolstoy"}]


async def test_autocomplete_applies_the_targets_filters_and_ordering(make_logged_in, many_authors):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Author": FilteredAuthorAdmin})
    results = await _choices(client, "field=author&q=")
    assert [item["text"] for item in results] == [f"Author {number:02d}" for number in range(9, 0, -1)]


async def test_autocomplete_needs_view_permission_on_the_target(make_logged_in, author):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Author": HiddenAuthorAdmin})
    assert (await client.get(f"{BOOK}/autocomplete?field=author&q=")).status_code == 403


async def test_autocomplete_refuses_fields_outside_the_form(make_logged_in, logged_in):
    assert (await logged_in.get(f"{BOOK}/autocomplete?q=x")).status_code == 404
    assert (await logged_in.get(f"{BOOK}/autocomplete?field=nope&q=")).status_code == 404
    assert (await logged_in.get(f"{BOOK}/autocomplete?field=title&q=")).status_code == 404
    excluded = make_logged_in(overrides={"models.Book": NoPublisherBookAdmin})
    assert (await excluded.get(f"{BOOK}/autocomplete?field=publisher&q=")).status_code == 404
    sensitive = make_logged_in(overrides={}, sensitive_patterns=("password", "secret", "token", "hash", "publisher"))
    assert (await sensitive.get(f"{BOOK}/autocomplete?field=publisher&q=")).status_code == 404
    assert (await sensitive.get(f"{BOOK}/autocomplete?field=author&q=")).status_code == 200


async def test_autocomplete_rejected_terms_give_no_results(logged_in, author):
    assert await _choices(logged_in, "field=author&q=" + "1" * 201) == []
    assert await _choices(logged_in, "field=author&q=" + "+".join(["1"] * 11)) == []
    assert await _choices(logged_in, "field=author&q=%00") == []


async def test_autocomplete_returns_plain_text_with_security_headers(logged_in, db):
    markup = await Author.create(name="<b>bold</b> & co")
    response = await logged_in.get(f"{BOOK}/autocomplete?field=author&q={markup.id}")
    assert response.json() == {"results": [{"id": str(markup.id), "text": "<b>bold</b> & co"}]}
    assert response.headers["content-type"] == "application/json"
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value


async def test_autocomplete_id_is_the_stored_to_field_value(make_kinds_logged_in):
    client = make_kinds_logged_in()
    await Gadget.create(code="c-1")
    results = (await client.get("/dev-admin/m/kinds.Sticker/autocomplete?field=gadget&q=")).json()["results"]
    assert [item["id"] for item in results] == ["c-1"]


async def test_autocomplete_needs_a_session(client, author):
    assert (await client.get(f"{BOOK}/autocomplete?field=author&q=")).status_code == 303


# Rendering


async def test_controls_follow_the_form_engine_rules(logged_in, book, superuser):
    text = (await logged_in.get(f"{BOOK}/{book.id}/")).text
    assert 'type="number"' not in text and " disabled" not in text
    assert re.search(r'<input type="text" inputmode="decimal" id="field-price" name="price" value="1(\.00)?" required>', text)
    assert re.search(r'<input type="text" id="field-title" name="title" value="Old" maxlength="255">', text)
    assert re.search(r'<select id="field-status" name="status" required>\s*<option value="draft" selected>draft</option>', text)
    assert '<input type="date" id="field-published_on" name="published_on" value="">' in text
    assert re.search(r'<textarea id="field-meta" name="meta" rows="8" class="json" spellcheck="false">\n</textarea>', text)
    assert f'data-url="/dev-admin/m/models.Book/autocomplete?field=author"' in text
    assert f'name="author" value="{book.author_id}"' in text and "Leo Tolstoy" in text
    assert 'data-nullable="true"' in text
    assert '<label for="field-title">Title</label>' in text
    assert ">History<" in text and ">Delete<" in text
    assert '<input type="hidden" name="tags" value="">' in text
    assert 'data-url="/dev-admin/m/models.Book/autocomplete?field=tags"' in text
    account = (await logged_in.get(f"/dev-admin/m/models.Account/{superuser.id}/")).text
    assert '<input type="checkbox" id="field-is_active" name="is_active" checked>' in account
    assert '<input type="checkbox" id="field-is_superuser" name="is_superuser" checked>' in account
    assert "value=\"\"" not in re.search(r'<input type="checkbox"[^>]*>', account)[0]


async def test_errors_are_linked_to_their_fields(logged_in, book):
    text = (await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "price": "abc"})).text
    assert 'aria-describedby="field-price-error" aria-invalid="true"' in text
    assert '<p class="field-error" id="field-price-error">Enter a number.</p>' in text
    assert '<div class="form-errors" role="alert"><p>Please correct the errors below.</p></div>' in text


async def test_time_fields_and_read_only_kinds(make_kinds_logged_in):
    client = make_kinds_logged_in()
    gadget = await Gadget.create(code="g", blob=b"x" * 500)
    text = (await client.get(f"/dev-admin/m/kinds.Gadget/{gadget.id}/")).text
    assert '<input type="datetime-local" step="0.001" id="field-happened_at"' in text
    assert '<input type="time" step="0.001" id="field-at_time"' in text
    assert 'name="created_at"' not in text and 'name="blob"' not in text and 'name="id"' not in text
    assert "…" in text


async def test_text_starting_with_a_newline_survives_an_untouched_save(logged_in, adapter):
    author = await Author.create(name="N", bio="\nfirst line")
    page = await logged_in.get(f"/dev-admin/m/models.Author/{author.id}/")
    assert '<textarea id="field-bio" name="bio" rows="4" class="textarea" spellcheck="true">\n\nfirst line</textarea>' in page.text
    response = await post_form(logged_in, f"/dev-admin/m/models.Author/{author.id}/", rendered_form(page))
    assert response.status_code == 303 and await adapter.history.recent(0, 10) == []


class FieldsetBookAdmin(BookAdmin):
    fieldsets = [
        ("Main", {"fields": ["title", "isbn"]}),
        ("Money", {"fields": ["price", "status", "author"], "collapsed": True}),
    ]


async def test_fieldsets_render_in_order_and_collapse(make_logged_in, book):
    client = make_logged_in(overrides={"models.Book": FieldsetBookAdmin})
    text = (await client.get(f"{BOOK}/{book.id}/")).text
    assert "<legend>Main</legend>" in text and '<details class="group"><summary>Money</summary>' in text
    assert text.index('name="title"') < text.index('name="isbn"') < text.index("Money") < text.index('name="price"')
    assert 'name="publisher"' not in text and 'name="meta"' not in text
    failed = await post_form(client, f"{BOOK}/{book.id}/", {**rendered_form(await client.get(f"{BOOK}/{book.id}/")), "price": "x"})
    assert '<details class="group" open><summary>Money</summary>' in failed.text


class AuthorShownBookAdmin(BookAdmin):
    readonly_fields = ["author"]


async def test_read_only_foreign_key_links_to_a_viewable_target(make_logged_in, book):
    client = make_logged_in(overrides={"models.Book": AuthorShownBookAdmin})
    text = (await client.get(f"{BOOK}/{book.id}/")).text
    assert f'<a href="/dev-admin/m/models.Author/{book.author_id}/">Leo Tolstoy</a>' in text
    assert 'name="author"' not in text
    hidden = make_logged_in(overrides={"models.Book": AuthorShownBookAdmin, "models.Author": HiddenAuthorAdmin})
    text = (await hidden.get(f"{BOOK}/{book.id}/")).text
    assert "Leo Tolstoy" not in text and "/m/models.Author/" not in text
    assert f'<div class="value">{book.author_id}</div>' in text


async def test_sensitive_fields_stay_off_a_rerendered_page(logged_in, superuser):
    data = {**form_of(superuser), "email": "x" * 300}
    page = await post_form(logged_in, f"/dev-admin/m/models.Account/{superuser.id}/", data)
    assert page.status_code == 400 and "At most 255 characters." in page.text
    assert "password_hash" not in page.text and "hash:pw" not in page.text and "api_token" not in page.text
    add = await logged_in.get("/dev-admin/m/models.Account/add")
    assert "password_hash" not in add.text and "api_token" not in add.text


async def test_every_test_model_survives_an_untouched_save_of_the_rendered_form(logged_in, books, review, superuser, adapter):
    await Publisher.create(name="House")
    keys = {"models.Account": Account, "models.Author": Author, "models.Book": Book, "models.Publisher": Publisher, "models.Review": Review}
    for key, model in keys.items():
        for obj in await model.all():
            path = f"/dev-admin/m/{key}/{obj.pk}/"
            page = await logged_in.get(path)
            assert page.status_code == 200, path
            response = await post_form(logged_in, path, rendered_form(page))
            assert response.status_code == 303, (path, response.text[-500:])
    assert await adapter.history.recent(0, 10) == []


async def test_pages_have_no_inline_script_style_or_handlers(make_logged_in, logged_in, book, review):
    read_only = make_logged_in(read_only_models=["models.Review"])
    pages = [
        await logged_in.get(f"{BOOK}/add"),
        await logged_in.get(f"{BOOK}/{book.id}/"),
        await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "price": "x"}),
        await read_only.get(f"/dev-admin/m/models.Review/{review.id}/"),
    ]
    for page in pages:
        assert page.status_code in (200, 400)
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page.text)
        assert not re.search(r"\sstyle=", page.text)
        assert not re.search(r"\son[a-z]+=", page.text)
        assert 'src="/dev-admin/static/autocomplete.js?v=' in page.text
        for name, value in SECURITY_HEADERS.items():
            assert page.headers[name] == value


class ForbiddingBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        raise HTTPException(403, "nope")


class CancelledBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        raise asyncio.CancelledError()


async def test_http_exception_from_save_model_is_passed_on(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": ForbiddingBookAdmin})
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    assert response.status_code == 403 and "Saving failed" not in response.text
    assert await adapter.history.recent(0, 10) == []


async def test_cancellation_inside_save_model_is_never_caught(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": CancelledBookAdmin})
    with pytest.raises(asyncio.CancelledError):
        await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    assert (await Book.get(id=book.id)).title == "Old"


@pytest.mark.parametrize("code", [".", ".."])
async def test_a_raw_path_with_an_encoded_dot_key_is_routed_to_that_object(make_kinds_logged_in, adapter, code):
    client = make_kinds_logged_in()
    encoded = {".": "%2E", "..": "%2E%2E"}[code]
    created = await post_form(client, f"{CHARKEY}/add", {"code": code, "_continue": "1"})
    assert created.status_code == 303 and _location(created) == f"{CHARKEY}/{encoded}/"
    assert f'href="{CHARKEY}/{encoded}/"' in (await client.get(f"{CHARKEY}/")).text
    page = await client.get(f"{CHARKEY}/{encoded}/")
    assert page.status_code == 200 and f'<p class="object-repr">{code}</p>' in page.text
    assert f'href="{CHARKEY}/{encoded}/history"' in page.text and f'action="{CHARKEY}/{encoded}/"' in page.text
    untouched = await post_form(client, f"{CHARKEY}/{encoded}/", {"_continue": "1"})
    assert _location(untouched) == f"{CHARKEY}/{encoded}/"
    assert [entry.kind for entry in await _history(adapter, "kinds.CharKey", code)] == ["create"]


def test_url_encodes_dot_segments(make_config):
    from starlette.requests import Request

    from devadmin import create_admin
    from devadmin.web.deps import url

    request = Request({"type": "http", "app": create_admin(make_config()), "root_path": "/dev-admin", "headers": []})
    assert url(request, "m", "kinds.CharKey", ".", "") == "/dev-admin/m/kinds.CharKey/%2E/"
    assert url(request, "m", "kinds.CharKey", "..", "history") == "/dev-admin/m/kinds.CharKey/%2E%2E/history"
    assert url(request, "m", "kinds.CharKey", "...", "") == "/dev-admin/m/kinds.CharKey/.../"


class HiddenPublisherAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


def _fk_markup(text, name):
    return re.search(rf'<div class="(autocomplete|fk-plain)"[^>]*>\s*<input [^>]*name="{name}"[^>]*>', text)


async def test_foreign_keys_to_hidden_or_excluded_models_get_a_plain_key_input(make_logged_in, book):
    hidden = make_logged_in(overrides={"models.Book": BookAdmin, "models.Publisher": HiddenPublisherAdmin})
    text = (await hidden.get(f"{BOOK}/{book.id}/")).text
    assert _fk_markup(text, "publisher")[1] == "fk-plain"
    assert _fk_markup(text, "author")[1] == "autocomplete"
    assert "field=publisher" not in text and "field=author" in text
    excluded = make_logged_in(exclude_models=["models.Publisher"])
    text = (await excluded.get(f"{BOOK}/{book.id}/")).text
    assert _fk_markup(text, "publisher")[1] == "fk-plain" and "data-autocomplete" in text
    page = await excluded.get(f"{BOOK}/{book.id}/")
    publisher = await Publisher.create(name="Kept")
    response = await post_form(excluded, f"{BOOK}/{book.id}/", {**rendered_form(page), "publisher": str(publisher.id)})
    assert response.status_code == 303 and (await Book.get(id=book.id)).publisher_id == publisher.id


def test_flash_cookie_is_secure_when_cookies_are(make_config):
    from starlette.requests import Request
    from starlette.responses import Response

    from devadmin import create_admin
    from devadmin.web.deps import set_flash

    for secure in (True, False):
        request = Request({"type": "http", "app": create_admin(make_config(secure_cookies=secure)), "root_path": "/dev-admin", "headers": []})
        response = Response()
        set_flash(response, request, "Saved.")
        cookie = response.headers["set-cookie"]
        assert cookie.startswith("devadmin_flash=") and "HttpOnly" in cookie and "Path=/dev-admin" in cookie
        assert ("Secure" in cookie) is secure


async def test_oversized_flash_cookie_is_ignored_and_cleared(logged_in, book):
    logged_in.cookies.set("devadmin_flash", "x" * 4000, domain="testserver.local", path="/dev-admin")
    page = await logged_in.get(f"{BOOK}/")
    assert page.status_code == 200 and 'class="flash"' not in page.text
    assert any(value.startswith('devadmin_flash=""') for value in page.headers.get_list("set-cookie"))


async def _raw_get(client, path, raw_path, root_path=""):
    from devadmin.auth import SESSION_COOKIE

    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    cookie = f"{SESSION_COOKIE}={client.cookies.get(SESSION_COOKIE)}".encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": raw_path,
        "query_string": b"",
        "root_path": root_path,
        "headers": [(b"host", b"testserver"), (b"cookie", cookie)],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    await client.asgi_app(scope, receive, send)
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return status, body.decode()


@pytest.mark.parametrize(
    ("root_path", "path", "raw_path"),
    [
        ("", "/dev-admin/m/kinds.CharKey/a/b/", b"/dev-admin/m/kinds.CharKey/a%2Fb/"),
        ("/proxy", "/proxy/dev-admin/m/kinds.CharKey/a/b/", b"/proxy/dev-admin/m/kinds.CharKey/a%2Fb/"),
        ("/proxy", "/proxy/dev-admin/m/kinds.CharKey/a/b/", b"/dev-admin/m/kinds.CharKey/a%2Fb/"),
        ("/pro xy", "/pro xy/dev-admin/m/kinds.CharKey/a/b/", b"/pro%20xy/dev-admin/m/kinds.CharKey/a%2Fb/"),
    ],
)
async def test_keys_with_a_slash_behind_a_root_path(make_kinds_logged_in, root_path, path, raw_path):
    client = make_kinds_logged_in()
    await CharKey.create(code="a/b")
    status, body = await _raw_get(client, path, raw_path, root_path)
    assert status == 200 and '<p class="object-repr">a/b</p>' in body


async def test_inconsistent_raw_path_fails_closed(make_kinds_logged_in):
    client = make_kinds_logged_in()
    await CharKey.create(code="a/b")
    status, _ = await _raw_get(client, "/dev-admin/m/kinds.CharKey/a/b/", b"/elsewhere/m/kinds.CharKey/a%2Fb/")
    assert status == 404
    status, _ = await _raw_get(client, "/dev-admin/m/kinds.CharKey/a/b/", b"/dev-admin/m/kinds.CharKey/x%2Fb/")
    assert status == 404


class ReadOnlyAuthorBookAdmin(BookAdmin):
    readonly_fields = ["author"]


async def test_autocomplete_term_rejected_by_a_host_validator_gives_no_results(logged_in, author, monkeypatch):
    from tortoise.validators import MaxValueValidator

    key = Author._meta.fields_map["id"]
    monkeypatch.setattr(key, "validators", [*key.validators, MaxValueValidator(author.id)])
    rejected = await logged_in.get(f"{BOOK}/autocomplete", params={"field": "author", "q": str(author.id + 1)})
    assert rejected.status_code == 200 and rejected.json() == {"results": []}
    accepted = await logged_in.get(f"{BOOK}/autocomplete", params={"field": "author", "q": str(author.id)})
    assert [item["text"] for item in accepted.json()["results"]] == ["Leo Tolstoy"]


@pytest.mark.parametrize(
    "options",
    [
        {"overrides": {"models.Book": BookAdmin, "models.Author": HiddenAuthorAdmin}},
        {"overrides": {"models.Book": BookAdmin}, "exclude_models": ["models.Author"]},
        {"overrides": {"models.Book": ReadOnlyAuthorBookAdmin, "models.Author": HiddenAuthorAdmin}},
        {"overrides": {"models.Book": ReadOnlyAuthorBookAdmin}, "exclude_models": ["models.Author"]},
    ],
    ids=["editable_hidden", "editable_excluded", "readonly_hidden", "readonly_excluded"],
)
async def test_a_foreign_key_to_a_model_the_user_may_not_view_shows_only_the_key(make_logged_in, book, options):
    client = make_logged_in(**options)
    page = await client.get(f"{BOOK}/{book.id}/")
    assert page.status_code == 200
    assert "Leo Tolstoy" not in page.text and f"/m/models.Author/{book.author_id}/" not in page.text


@pytest.mark.parametrize("admin_class", [BookAdmin, ReadOnlyAuthorBookAdmin], ids=["editable", "readonly"])
async def test_a_foreign_key_to_a_viewable_model_keeps_its_display_text(make_logged_in, book, admin_class):
    client = make_logged_in(overrides={"models.Book": admin_class})
    page = await client.get(f"{BOOK}/{book.id}/")
    assert "Leo Tolstoy" in page.text


async def test_a_form_without_foreign_keys_describes_no_other_model(logged_in, author, adapter, monkeypatch):
    assert (await logged_in.get(f"/dev-admin/m/models.Author/{author.id}/")).status_code == 200
    described = []
    describe = adapter.describe

    def spy(model):
        described.append(model)
        return describe(model)

    monkeypatch.setattr(adapter, "describe", spy)
    response = await post_form(logged_in, f"/dev-admin/m/models.Author/{author.id}/", {**form_of(author), "name": "Lev"})
    assert response.status_code == 303 and (await Author.get(id=author.id)).name == "Lev"
    assert set(described) <= {Author, Account}


class _SearchedAuthorAdmin(ModelAdmin):
    search_fields = ["name", "=id", "^name", "bio"]


class _UnsearchedAuthorAdmin(ModelAdmin):
    search_fields = []


async def test_the_foreign_key_widget_says_what_the_target_searches(make_logged_in, book):
    plain = make_logged_in()
    text = (await plain.get(f"{BOOK}/{book.id}/")).text
    assert 'data-searches="id"' in _fk_markup(text, "author")[0] and 'placeholder="Search by id"' in _fk_markup(text, "author")[0]
    searched = make_logged_in(overrides={"models.Book": BookAdmin, "models.Author": _SearchedAuthorAdmin})
    text = (await searched.get(f"{BOOK}/{book.id}/")).text
    assert 'data-searches="name, id, bio"' in text and 'placeholder="Search by name, id, bio"' in text
    unsearched = make_logged_in(overrides={"models.Book": BookAdmin, "models.Author": _UnsearchedAuthorAdmin})
    text = (await unsearched.get(f"{BOOK}/{book.id}/")).text
    widget = _fk_markup(text, "author")
    assert widget[1] == "autocomplete"
    assert "data-searches" not in widget[0] and "placeholder" not in widget[0]


# Display time zone


GADGET = "/dev-admin/m/kinds.Gadget"


async def test_date_times_are_shown_and_typed_in_the_display_zone(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(timezone="Asia/Tashkent")
    gadget = await Gadget.create(code="g", happened_at=datetime(2026, 12, 1, 10, 30, tzinfo=UTC))
    page = await client.get(f"{GADGET}/{gadget.id}/")
    assert re.search(
        r'name="happened_at" value="2026-12-01T15:30:00">\s*<span class="hint">Asia/Tashkent</span>', page.text
    )
    assert re.search(r'name="at_time" value="">\s*<span class="hint">UTC</span>', page.text)
    created = (await Gadget.get(id=gadget.id)).created_at.astimezone(ZoneInfo("Asia/Tashkent"))
    shown = created.replace(tzinfo=None).isoformat(timespec="milliseconds" if created.microsecond // 1000 else "seconds")
    assert f"{shown} Asia/Tashkent</div>" in page.text
    response = await post_form(client, f"{GADGET}/{gadget.id}/", {**rendered_form(page), "happened_at": "2026-12-01T16:45"})
    assert response.status_code == 303
    assert (await Gadget.get(id=gadget.id)).happened_at == datetime(2026, 12, 1, 11, 45, tzinfo=UTC)
    (entry,) = await _history(adapter, "kinds.Gadget", gadget.id)
    assert entry.changes[0].changes["happened_at"] == {
        "old": "2026-12-01T10:30:00+00:00", "new": "2026-12-01T11:45:00+00:00"
    }


@pytest.mark.parametrize("moment", [
    datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
    datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
    datetime(2026, 10, 25, 1, 0, 0, 250000, tzinfo=UTC),
    datetime(2026, 3, 29, 1, 0, tzinfo=UTC),
])
async def test_an_untouched_save_writes_nothing_across_daylight_saving_changes(make_kinds_logged_in, adapter, moment):
    client = make_kinds_logged_in(timezone="Europe/Berlin")
    gadget = await Gadget.create(code="g", happened_at=moment)
    form = rendered_form(await client.get(f"{GADGET}/{gadget.id}/"))
    for submitted in (form, {**form, "happened_at": form["happened_at"].removesuffix(":00")}):
        response = await post_form(client, f"{GADGET}/{gadget.id}/", submitted)
        assert response.status_code == 303
    assert await adapter.history.recent(0, 10) == []
    assert (await Gadget.get(id=gadget.id)).happened_at == moment


async def test_a_time_the_clocks_skip_is_refused_by_the_form(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(timezone="Europe/Berlin")
    gadget = await Gadget.create(code="g")
    page = await client.get(f"{GADGET}/{gadget.id}/")
    response = await post_form(client, f"{GADGET}/{gadget.id}/", {**rendered_form(page), "happened_at": "2026-03-29T02:30"})
    assert response.status_code == 400
    assert "This time does not exist in Europe/Berlin: the clocks skip it." in response.text
    assert (await Gadget.get(id=gadget.id)).happened_at is None


async def test_a_new_object_reads_its_date_time_in_the_display_zone(make_kinds_logged_in):
    client = make_kinds_logged_in(timezone="Asia/Tashkent")
    page = await client.get(f"{GADGET}/add")
    assert re.search(r'name="happened_at" value="">\s*<span class="hint">Asia/Tashkent</span>', page.text)
    response = await post_form(client, f"{GADGET}/add", {**rendered_form(page), "code": "new", "happened_at": "2026-12-01T05:00"})
    assert response.status_code == 303
    assert (await Gadget.get(code="new")).happened_at == datetime(2026, 12, 1, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize("zone, moment, shown, typed, expected", [
    ("Asia/Tashkent", datetime.max.replace(tzinfo=UTC), "9999-12-31T23:59:59.999", "9999-12-31T12:00",
     datetime(9999, 12, 31, 12, 0, tzinfo=UTC)),
    ("America/New_York", datetime.min.replace(tzinfo=UTC), "0001-01-01T00:00:00", "0001-01-01T05:00",
     datetime(1, 1, 1, 5, 0, tzinfo=UTC)),
])
async def test_a_date_time_the_zone_cannot_hold_is_edited_in_utc(make_kinds_logged_in, adapter, zone, moment, shown, typed, expected):
    client = make_kinds_logged_in(timezone=zone)
    gadget = await Gadget.create(code="g", happened_at=moment)
    page = await client.get(f"{GADGET}/{gadget.id}/")
    assert re.search(rf'name="happened_at" value="{shown}">\s*<span class="hint">UTC</span>', page.text)
    created = re.search(r'<span class="label">Created at</span>\s*<div class="value">([^<]*)</div>', page.text)
    assert created is not None and created[1].endswith(f" {zone}")
    form = rendered_form(page)
    assert (await post_form(client, f"{GADGET}/{gadget.id}/", form)).status_code == 303
    assert await adapter.history.recent(0, 10) == []
    response = await post_form(client, f"{GADGET}/{gadget.id}/", {**form, "happened_at": typed})
    assert response.status_code == 303
    assert (await Gadget.get(id=gadget.id)).happened_at == expected


# Many-to-many fields


from devadmin.adapters.base import Filter  # noqa: E402
from tests.app.models import Tag  # noqa: E402


async def _tag_names(book) -> list[str]:
    return sorted(tag.name for tag in await (await Book.get(id=book.id)).tags.all())


async def _tags(*names):
    return [await Tag.create(name=name) for name in names]


def _link_change(entry, name="tags"):
    return entry.changes[0].changes[name]


async def test_links_are_added_and_removed_in_one_save_with_one_history_entry(logged_in, book, adapter):
    classic, russian, drama = await _tags("classic", "russian", "drama")
    await book.tags.add(classic, russian)
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    assert re.search(rf'<input type="checkbox" name="tags" value="{classic.id}" checked> classic \(#{classic.id}\)', page.text)
    response = await post_form(
        logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New", "tags": ["", str(russian.id), str(drama.id)]}
    )
    assert response.status_code == 303
    assert await _tag_names(book) == ["drama", "russian"]
    entries = await _history(adapter, "models.Book", book.id)
    assert len(entries) == 1 and entries[0].kind == "update"
    assert entries[0].changes[0].changes["title"] == {"old": "Old", "new": "New"}
    assert _link_change(entries[0]) == {
        "old": [{"pk": classic.id, "repr": "classic"}, {"pk": russian.id, "repr": "russian"}],
        "new": [{"pk": russian.id, "repr": "russian"}, {"pk": drama.id, "repr": "drama"}],
    }
    assert entries[0].changes[0].field_labels["tags"] == {"label": "Tags", "type": "m2m"}


async def test_only_adding_or_only_removing_links_is_a_change_of_its_own(logged_in, book, adapter):
    (classic,) = await _tags("classic")
    added = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(classic.id)]})
    assert added.status_code == 303 and await _tag_names(book) == ["classic"]
    removed = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})
    assert removed.status_code == 303 and await _tag_names(book) == []
    entries = await _history(adapter, "models.Book", book.id)
    assert [_link_change(entry) for entry in entries] == [
        {"old": [{"pk": classic.id, "repr": "classic"}], "new": []},
        {"old": [], "new": [{"pk": classic.id, "repr": "classic"}]},
    ]
    assert [set(entry.changes[0].changes) for entry in entries] == [{"tags"}, {"tags"}]


async def test_the_add_form_writes_links_after_creating_the_object(logged_in, author, adapter):
    classic, russian = await _tags("classic", "russian")
    data = {
        "title": "Fresh", "isbn": "fresh", "price": "1", "status": "draft", "author": str(author.id),
        "tags": ["", str(classic.id), str(russian.id)],
    }
    response = await post_form(logged_in, f"{BOOK}/add", data)
    assert response.status_code == 303
    book = await Book.get(isbn="fresh")
    assert await _tag_names(book) == ["classic", "russian"]
    entry = (await _history(adapter, "models.Book", book.id))[0]
    assert entry.kind == "create"
    assert _link_change(entry) == {
        "old": [], "new": [{"pk": classic.id, "repr": "classic"}, {"pk": russian.id, "repr": "russian"}]
    }
    page = await logged_in.get(f"{BOOK}/add")
    assert '<input type="hidden" name="tags" value="">' in page.text
    assert 'name="tags" value="" autocomplete="off"' in page.text


async def test_an_untouched_form_with_reordered_or_repeated_links_writes_nothing(logged_in, book, adapter, statements):
    classic, russian = await _tags("classic", "russian")
    await book.tags.add(classic, russian)
    statements.clear()
    data = {**form_of(book), "tags": [str(russian.id), "", str(classic.id), str(russian.id), " "]}
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", data)
    assert response.status_code == 303
    assert not [sql for sql in statements if _WRITES.match(sql)]
    assert 'Book "Old" was not changed.' in unescape((await logged_in.get(_location(response))).text)
    assert await _history(adapter, "models.Book", book.id) == []
    assert await _tag_names(book) == ["classic", "russian"]


async def test_a_form_without_the_link_field_leaves_the_links_alone(logged_in, book, adapter):
    (classic,) = await _tags("classic")
    await book.tags.add(classic)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Other"})
    assert response.status_code == 303 and await _tag_names(book) == ["classic"]
    assert set((await _history(adapter, "models.Book", book.id))[0].changes[0].changes) == {"title"}


@pytest.mark.parametrize("value", ["abc", "1.5", "99999999999999999999999", "\x00"])
async def test_a_key_of_the_wrong_type_is_refused_with_nothing_written(logged_in, book, adapter, value):
    (classic,) = await _tags("classic")
    response = await post_form(
        logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Changed", "tags": ["", str(classic.id), value]}
    )
    assert response.status_code == 400 and "Not a valid choice" in response.text
    assert (await Book.get(id=book.id)).title == "Old" and await _tag_names(book) == []
    assert await _history(adapter, "models.Book", book.id) == []


async def test_a_missing_target_is_refused_and_valid_choices_stay_checked(logged_in, book, adapter):
    (classic,) = await _tags("classic")
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(classic.id), "999"]})
    assert response.status_code == 400
    assert "Not a valid choice: #999." in response.text
    assert re.search(rf'value="{classic.id}" checked> classic', response.text)
    assert await _tag_names(book) == [] and await _history(adapter, "models.Book", book.id) == []


class ScopedTagAdmin(ModelAdmin):
    def get_queryset_filters(self, request):
        return [Filter("name", "istartswith", "v")]


class HiddenTagAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


async def test_a_target_outside_the_row_scope_cannot_be_added(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": ScopedTagAdmin})
    visible, secret = await _tags("visible", "secret")
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(secret.id)]})
    assert response.status_code == 400 and f"#{secret.id}" in response.text and "secret" not in response.text
    assert await _tag_names(book) == []
    results = (await client.get(f"{BOOK}/autocomplete?field=tags&q=")).json()["results"]
    assert results == [{"id": str(visible.id), "text": "visible"}]
    ok = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(visible.id)]})
    assert ok.status_code == 303 and await _tag_names(book) == ["visible"]


async def test_a_link_to_a_hidden_row_is_shown_by_key_kept_and_cannot_be_removed(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": ScopedTagAdmin})
    visible, secret = await _tags("visible", "secret")
    await book.tags.add(visible, secret)
    page = await client.get(f"{BOOK}/{book.id}/")
    assert f"#{secret.id}" in page.text and "secret" not in page.text
    assert f'value="{secret.id}"' not in page.text
    assert "1 linked row you cannot see is kept." in page.text
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})
    assert response.status_code == 303 and await _tag_names(book) == ["secret"]
    change = _link_change((await _history(adapter, "models.Book", book.id))[0])
    assert [item["pk"] for item in change["old"]] == [visible.id, secret.id]
    assert [item["pk"] for item in change["new"]] == [secret.id]
    again = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(secret.id)]})
    assert again.status_code == 303 and await _tag_names(book) == ["secret"]
    assert len(await _history(adapter, "models.Book", book.id)) == 1


async def test_links_to_a_model_the_viewer_cannot_see_are_read_only_keys(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": HiddenTagAdmin})
    (secret,) = await _tags("secret")
    await book.tags.add(secret)
    page = await client.get(f"{BOOK}/{book.id}/")
    assert f"#{secret.id}" in page.text and "secret" not in page.text
    assert 'name="tags"' not in page.text
    assert (await client.get(f"{BOOK}/autocomplete?field=tags&q=")).status_code == 403
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})
    assert response.status_code == 303 and await _tag_names(book) == ["secret"]


async def test_more_links_than_the_bound_make_the_field_read_only(logged_in, book, adapter):
    from devadmin.core.links import MAX_LINKS

    await Tag.bulk_create([Tag(name=f"t{number}") for number in range(MAX_LINKS + 1)])
    await adapter.add_links(Book, "tags", book.id, [tag.id for tag in await Tag.all()])
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    assert f"More than {MAX_LINKS} links: too many to edit here." in page.text
    assert 'name="tags"' not in page.text
    untouched = await post_form(logged_in, f"{BOOK}/{book.id}/", rendered_form(page))
    assert untouched.status_code == 303
    fallback = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})
    assert fallback.status_code == 303
    first = str((await Tag.all().order_by("id").first()).id)
    shown = {**form_of(book), "tags": [""], "_shown.tags": f'["{first}"]'}
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", shown)
    assert response.status_code == 400 and "this field cannot be edited here any more" in response.text
    assert len(await (await Book.get(id=book.id)).tags.all()) == MAX_LINKS + 1


async def test_adding_beyond_the_bound_is_refused(logged_in, book, adapter):
    from devadmin.core.links import MAX_LINKS

    await Tag.bulk_create([Tag(name=f"t{number}") for number in range(MAX_LINKS + 1)])
    tags = [tag.id for tag in await Tag.all().order_by("id")]
    await adapter.add_links(Book, "tags", book.id, tags[:MAX_LINKS])
    response = await post_form(
        logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", *[str(pk) for pk in tags]]}
    )
    assert response.status_code == 400 and f"At most {MAX_LINKS} links can be set here." in response.text
    assert len(await (await Book.get(id=book.id)).tags.all()) == MAX_LINKS


class ReadOnlyTagsBookAdmin(BookAdmin):
    readonly_fields = ["tags"]


class NoTagsBookAdmin(BookAdmin):
    exclude = ["tags"]


class PlacedTagsBookAdmin(BookAdmin):
    fieldsets = [(None, {"fields": ["title", "tags"]}), ("More", {"fields": ["isbn"], "collapsed": True})]


async def test_admin_options_place_hide_and_lock_the_link_field(make_logged_in, book, adapter):
    (classic,) = await _tags("classic")
    await book.tags.add(classic)
    locked = make_logged_in(overrides={"models.Book": ReadOnlyTagsBookAdmin})
    page = await locked.get(f"{BOOK}/{book.id}/")
    assert "classic (#" in page.text and 'name="tags"' not in page.text
    assert (await post_form(locked, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})).status_code == 303
    assert await _tag_names(book) == ["classic"]
    hidden = make_logged_in(overrides={"models.Book": NoTagsBookAdmin})
    page = await hidden.get(f"{BOOK}/{book.id}/")
    assert "field-tags" not in page.text and "classic" not in page.text
    assert (await post_form(hidden, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})).status_code == 303
    assert await _tag_names(book) == ["classic"]
    assert (await hidden.get(f"{BOOK}/autocomplete?field=tags&q=")).status_code == 404
    placed = make_logged_in(overrides={"models.Book": PlacedTagsBookAdmin})
    page = await placed.get(f"{BOOK}/{book.id}/")
    assert page.text.index('name="title"') < page.text.index('name="tags"') < page.text.index('name="isbn"')
    response = await post_form(placed, f"{BOOK}/{book.id}/", {"title": "Old", "isbn": "1", "tags": [""]})
    assert response.status_code == 303 and await _tag_names(book) == []


async def test_a_read_only_model_and_a_sensitive_name_never_edit_links(make_logged_in, book, adapter):
    (classic,) = await _tags("classic")
    await book.tags.add(classic)
    read_only = make_logged_in(read_only_models=["models.Book"])
    page = await read_only.get(f"{BOOK}/{book.id}/")
    assert "classic (#" in page.text and 'name="tags"' not in page.text
    assert (await post_form(read_only, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})).status_code == 403
    sensitive = make_logged_in(sensitive_patterns=("password", "secret", "token", "hash", "tags"))
    page = await sensitive.get(f"{BOOK}/{book.id}/")
    assert "field-tags" not in page.text and "classic" not in page.text
    assert (await post_form(sensitive, f"{BOOK}/{book.id}/", {**form_of(book), "tags": [""]})).status_code == 303
    assert (await sensitive.get(f"{BOOK}/autocomplete?field=tags&q=")).status_code == 404
    assert await _tag_names(book) == ["classic"] and await _history(adapter, "models.Book", book.id) == []


async def test_service_save_model_gets_no_links_and_the_panel_writes_them_after_it(make_logged_in, book, adapter):
    (classic,) = await _tags("classic")
    _SERVICE_CALLS.clear()
    client = make_logged_in(overrides={"models.Book": ServiceBackedBookAdmin})
    response = await post_form(
        client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Served", "tags": ["", str(classic.id)]}
    )
    assert response.status_code == 303 and _SERVICE_CALLS == [("service", False)]
    assert await _tag_names(book) == ["classic"]
    entry = (await _history(adapter, "models.Book", book.id))[0]
    assert set(entry.changes[0].changes) == {"title", "tags"}
    only_links = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(await Book.get(id=book.id)), "tags": [""]})
    assert only_links.status_code == 303 and _SERVICE_CALLS == [("service", False), ("service", False)]
    assert await _tag_names(book) == []


async def test_transactional_save_model_and_its_links_roll_back_together(make_logged_in, book, adapter, monkeypatch):
    (classic,) = await _tags("classic")
    client = make_logged_in(overrides={"models.Book": TransactionalBookAdmin})

    async def refuse(*args, **kwargs):
        raise IntegrityError("link refused")

    monkeypatch.setattr(client.devadmin.config.adapter, "add_links", refuse)
    response = await post_form(
        client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Rolled", "tags": ["", str(classic.id)]}
    )
    assert response.status_code == 400 and "The database rejected this change: link refused" in response.text
    assert (await Book.get(id=book.id)).title == "Old" and await _tag_names(book) == []
    assert await _history(adapter, "models.Book", book.id) == []


async def test_a_failing_save_model_writes_no_links(make_logged_in, book, adapter):
    (classic,) = await _tags("classic")
    client = make_logged_in(overrides={"models.Book": FailingServiceBookAdmin})
    response = await post_form(
        client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Nope", "tags": ["", str(classic.id)]}
    )
    assert response.status_code == 400 and await _tag_names(book) == []


async def test_self_referential_links_with_custom_through_and_keys_are_editable(make_kinds_logged_in, adapter):
    from tests.app.kinds import Peer

    client = make_kinds_logged_in()
    ann, bob = await Peer.create(name="ann"), await Peer.create(name="bob")
    path = f"/dev-admin/m/kinds.Peer/{ann.id}/"
    response = await post_form(client, path, {"name": "ann", "friends": ["", str(bob.id), str(ann.id)]})
    assert response.status_code == 303
    assert sorted(peer.name for peer in await ann.friends.all()) == ["ann", "bob"]
    assert [peer.name for peer in await bob.friend_of.all()] == ["ann"]
    entry = (await _history(adapter, "kinds.Peer", ann.id))[0]
    assert _link_change(entry, "friends")["new"] == [{"pk": ann.id, "repr": "ann"}, {"pk": bob.id, "repr": "bob"}]
    page = await client.get(f"/dev-admin/m/kinds.Peer/{bob.id}/")
    assert "ann" not in page.text.split('name="friends"', 1)[1].split("</ul>", 1)[0]


async def test_links_to_uuid_and_string_keys_are_editable(make_kinds_logged_in, adapter):
    from tests.app.kinds import Shelf

    client = make_kinds_logged_in()
    gadget = await Gadget.create(code="g-1")
    key = await CharKey.create(code="K 1")
    shelf = await Shelf.create(name="s")
    path = f"/dev-admin/m/kinds.Shelf/{shelf.id}/"
    response = await post_form(
        client, path, {"name": "s", "gadgets": ["", str(gadget.id).upper()], "keys": ["", "K 1"]}
    )
    assert response.status_code == 303
    assert [row.id for row in await shelf.gadgets.all()] == [gadget.id]
    assert [row.code for row in await shelf.keys.all()] == ["K 1"]
    page = await client.get(path)
    assert f'value="{gadget.id}" checked' in page.text and 'value="K 1" checked' in page.text
    untouched = await post_form(client, path, rendered_form(page))
    assert untouched.status_code == 303 and len(await _history(adapter, "kinds.Shelf", shelf.id)) == 1
    results = (await client.get(f"/dev-admin/m/kinds.Shelf/autocomplete?field=keys&q=")).json()["results"]
    assert results == [{"id": "K 1", "text": "K 1"}]


class RowRuleTagAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return obj is None or obj.name != "secret"


async def test_a_row_the_target_admin_refuses_to_show_is_neither_offered_nor_named(make_logged_in, book):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": RowRuleTagAdmin})
    visible, secret = await _tags("visible", "secret")
    await book.tags.add(secret)
    results = (await client.get(f"{BOOK}/autocomplete?field=tags&q=")).json()["results"]
    assert results == [{"id": str(visible.id), "text": "visible"}]
    page = await client.get(f"{BOOK}/{book.id}/")
    assert "secret" not in page.text and f"#{secret.id}" in page.text
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(visible.id)]})
    assert response.status_code == 303 and await _tag_names(book) == ["secret", "visible"]


async def test_the_form_link_budget_makes_later_link_fields_read_only(make_kinds_logged_in, monkeypatch):
    import devadmin.web.links
    from tests.app.kinds import Shelf

    monkeypatch.setattr(devadmin.web.links, "FORM_FIELDS", 18)
    client = make_kinds_logged_in()
    shelf = await Shelf.create(name="s")
    await shelf.gadgets.add(await Gadget.create(code="g"))
    await shelf.keys.add(await CharKey.create(code="k"))
    page = await client.get(f"/dev-admin/m/kinds.Shelf/{shelf.id}/")
    assert 'name="gadgets"' in page.text and 'name="keys"' not in page.text
    assert "This form has too many inputs to edit these links here. Removing links from the fields above, saving and reloading the page lets you edit them." in page.text


async def test_the_add_form_with_a_service_save_model_links_the_returned_object(make_logged_in, author, adapter):
    (classic,) = await _tags("classic")
    _SERVICE_CALLS.clear()
    client = make_logged_in(overrides={"models.Book": ServiceBackedBookAdmin})
    data = {
        "title": "Served", "isbn": "served", "price": "1", "status": "draft", "author": str(author.id),
        "tags": ["", str(classic.id)],
    }
    response = await post_form(client, f"{BOOK}/add", data)
    assert response.status_code == 303 and _SERVICE_CALLS == [("service", True)]
    book = await Book.get(isbn="served")
    assert await _tag_names(book) == ["classic"]
    assert set((await _history(adapter, "models.Book", book.id))[0].changes[0].changes) >= {"title", "tags"}


def _rooms(page) -> dict[str, int]:
    return {
        name: int(room)
        for name, room in re.findall(r'data-name="([^"]+)" data-list="[^"]+" data-room="(\d+)"', page.text)
    }


def _entries(data) -> int:
    return sum(len(value) if isinstance(value, list) else 1 for value in data.values()) + 1


async def _fill_to_the_limit(client, path, keys_by_field):
    page = await client.get(path)
    rooms = _rooms(page)
    data = rendered_form(page)
    for name, keys in keys_by_field.items():
        data[name] = [*data[name], *keys[: rooms[name]]]
    return page, rooms, data


async def test_two_link_fields_filled_to_their_room_fit_the_form_parser(make_kinds_logged_in):
    from devadmin.core.links import FORM_FIELDS
    from tests.app.kinds import Shelf

    client = make_kinds_logged_in()
    shelf = await Shelf.create(name="s")
    await Gadget.bulk_create([Gadget(code=f"g{number}") for number in range(600)])
    await CharKey.bulk_create([CharKey(code=f"k{number}") for number in range(600)])
    gadgets = [str(row.id) for row in await Gadget.all()]
    keys = [row.code for row in await CharKey.all()]
    path = f"/dev-admin/m/kinds.Shelf/{shelf.id}/"
    page, rooms, data = await _fill_to_the_limit(client, path, {"gadgets": gadgets, "keys": keys})
    assert rooms["gadgets"] > 400 and rooms["keys"] > 400
    assert _entries(data) <= FORM_FIELDS
    response = await post_form(client, path, data)
    assert response.status_code == 303
    assert len(await shelf.gadgets.all()) == rooms["gadgets"] and len(await shelf.keys.all()) == rooms["keys"]
    second = await client.get(path)
    assert _entries(rendered_form(second)) + sum(_rooms(second).values()) <= FORM_FIELDS


async def test_adding_more_than_the_room_is_a_field_error_not_a_lost_form(make_kinds_logged_in):
    from tests.app.kinds import Crate

    client = make_kinds_logged_in()
    crate = await Crate.create(name="c")
    await CharKey.bulk_create([CharKey(code=f"k{number:04d}") for number in range(1000)])
    keys = [row.code for row in await CharKey.all().order_by("code")]
    path = f"/dev-admin/m/kinds.Crate/{crate.id}/"
    page, rooms, data = await _fill_to_the_limit(
        client, path, {"kept": keys[:400], "held": keys[400:800], "loose": keys[600:1000]}
    )
    assert set(rooms) == {"kept", "held", "loose"} and min(rooms.values()) > 300
    data["kept"] = [*data["kept"], keys[999]]
    response = await post_form(client, path, data)
    assert response.status_code == 400 and "The form could not be read." not in response.text
    assert f"At most {rooms['kept']} links can be added to this field in one save." in response.text
    assert await crate.kept.all() == []
    assert _rooms(response)["kept"] == 0
    data["kept"] = data["kept"][:-1]
    assert (await post_form(client, path, data)).status_code == 303
    assert [len(await getattr(crate, name).all()) for name in ("kept", "held", "loose")] == [
        rooms["kept"], rooms["held"], rooms["loose"]
    ]


async def test_a_stale_form_applies_only_what_this_user_changed(logged_in, book, adapter):
    classic, russian, drama = await _tags("classic", "russian", "drama")
    await book.tags.add(classic, russian)
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    await book.tags.add(drama)
    await book.tags.remove(russian)
    untouched = await post_form(logged_in, f"{BOOK}/{book.id}/", rendered_form(page))
    assert untouched.status_code == 303 and await _tag_names(book) == ["classic", "drama"]
    assert await _history(adapter, "models.Book", book.id) == []
    data = rendered_form(page)
    data["tags"] = [value for value in data["tags"] if value != str(classic.id)]
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", data)
    assert response.status_code == 303 and await _tag_names(book) == ["drama"]
    change = _link_change((await _history(adapter, "models.Book", book.id))[0])
    assert [item["pk"] for item in change["old"]] == [classic.id, drama.id]
    assert [item["pk"] for item in change["new"]] == [drama.id]


async def test_a_string_key_is_taken_exactly_before_it_is_stripped(make_kinds_logged_in):
    from tests.app.kinds import Shelf

    client = make_kinds_logged_in()
    await CharKey.create(code="a ")
    await CharKey.create(code="a")
    await CharKey.create(code="b")
    shelf = await Shelf.create(name="s")
    path = f"/dev-admin/m/kinds.Shelf/{shelf.id}/"
    response = await post_form(client, path, {"name": "s", "keys": ["", "a ", " b "]})
    assert response.status_code == 303
    assert sorted(row.code for row in await shelf.keys.all()) == ["a ", "b"]


async def test_link_autocomplete_looks_past_rows_the_viewer_may_not_see(make_logged_in, db):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": RowRuleTagAdmin})
    visible = await Tag.create(name="visible")
    await Tag.bulk_create([Tag(name="secret") for _ in range(60)])
    results = (await client.get(f"{BOOK}/autocomplete?field=tags&q=")).json()["results"]
    assert results == [{"id": str(visible.id), "text": "visible"}]


async def test_after_an_error_a_link_added_meanwhile_is_shown_checked_and_counted_as_shown(logged_in, book, adapter):
    classic, drama = await _tags("classic", "drama")
    await book.tags.add(classic)
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    await book.tags.add(drama)
    data = {**rendered_form(page), "price": "x"}
    failed = await post_form(logged_in, f"{BOOK}/{book.id}/", data)
    assert failed.status_code == 400
    assert re.search(rf'value="{drama.id}" checked> drama', failed.text)
    resubmitted = rendered_form(failed)
    assert set(json.loads(resubmitted[f"_shown.tags"])) == {str(classic.id), str(drama.id)}
    resubmitted["price"] = "1"
    resubmitted["tags"] = [value for value in resubmitted["tags"] if value != str(drama.id)]
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", resubmitted)
    assert response.status_code == 303 and await _tag_names(book) == ["classic"]


async def test_edits_to_a_link_field_that_lost_its_room_are_refused(make_kinds_logged_in, monkeypatch, adapter):
    import devadmin.web.links
    from tests.app.kinds import Shelf

    monkeypatch.setattr(devadmin.web.links, "FORM_FIELDS", 18)
    client = make_kinds_logged_in()
    shelf = await Shelf.create(name="s")
    await shelf.gadgets.add(await Gadget.create(code="g1"))
    await CharKey.create(code="k")
    path = f"/dev-admin/m/kinds.Shelf/{shelf.id}/"
    page = await client.get(path)
    assert 'name="keys"' in page.text
    await shelf.gadgets.add(await Gadget.create(code="g2"))
    untouched = await post_form(client, path, rendered_form(page))
    assert untouched.status_code == 303
    data = rendered_form(page)
    data["keys"] = [*data["keys"], "k"]
    data["name"] = "renamed"
    response = await post_form(client, path, data)
    assert response.status_code == 400
    assert "Nothing was saved, because this field cannot be edited here any more:" in unescape(response.text)
    assert await shelf.keys.all() == [] and (await Shelf.get(id=shelf.id)).name == "s"


def test_the_link_box_never_submits_on_enter_and_names_a_typed_key():
    from pathlib import Path

    import devadmin

    script = (Path(devadmin.__file__).parent / "web" / "static" / "autocomplete.js").read_text()
    enter = script.split('event.key === "Enter"', 1)[1].split('event.key === "Escape"', 1)[0]
    assert "} else if (handlers.many) {\n          event.preventDefault();" in enter
    assert "many: true" in script
    assert '"Will be added as key " + typed + " when you save, unless you pick a result."' in script
    assert "innerHTML" not in script and "style." not in script


async def test_after_an_error_the_shown_keys_are_exactly_the_links_the_page_shows(logged_in, book):
    import json

    classic, russian = await _tags("classic", "russian")
    await book.tags.add(classic, russian)
    first = await logged_in.get(f"{BOOK}/{book.id}/")
    await book.tags.remove(classic)
    data = rendered_form(first)
    data["price"] = "abc"
    second = await post_form(logged_in, f"{BOOK}/{book.id}/", data)
    assert second.status_code == 400
    shown = json.loads(unescape(re.search(r'name="_shown.tags" value="([^"]*)"', second.text)[1]))
    assert shown == [str(russian.id)]
    await book.tags.add(classic)
    again = rendered_form(second)
    again["price"] = "3"
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", again)
    assert response.status_code == 303 and await _tag_names(book) == ["classic", "russian"]


async def test_without_shown_keys_a_concurrent_link_change_does_not_refuse_a_read_only_field(make_logged_in, book):
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": HiddenTagAdmin})
    secret, other = await _tags("secret", "other")
    await book.tags.add(secret)
    await book.tags.add(other)
    data = {**form_of(book), "title": "Renamed", "tags": ["", str(secret.id)]}
    response = await post_form(client, f"{BOOK}/{book.id}/", data)
    assert response.status_code == 303 and (await Book.get(id=book.id)).title == "Renamed"
    assert await _tag_names(book) == ["other", "secret"]


_HOOK_DATA: list[tuple[dict, bool]] = []


class RefusingBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        raise PermissionError("books are frozen")


class RecordingTransactionalBookAdmin(BookAdmin):
    transactional = True

    async def save_model(self, request, obj, data, is_new):
        assert _in_transaction()
        _HOOK_DATA.append((dict(data), is_new))
        return await _service_write(obj, data, is_new)


class RecordingServiceBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        assert not _in_transaction()
        _HOOK_DATA.append((dict(data), is_new))
        return await _service_write(obj, data, is_new)


async def test_a_refusing_save_model_also_refuses_a_save_that_changes_only_links(make_logged_in, book, adapter):
    (classic,) = await _tags("classic")
    client = make_logged_in(overrides={"models.Book": RefusingBookAdmin})
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(classic.id)]})
    assert response.status_code == 400 and "Saving failed: books are frozen" in response.text
    assert await _tag_names(book) == [] and await adapter.history.recent(0, 10) == []


@pytest.mark.parametrize("admin_class", [RecordingTransactionalBookAdmin, RecordingServiceBookAdmin])
async def test_a_save_model_is_called_with_empty_data_for_a_link_only_save(make_logged_in, book, adapter, admin_class):
    (classic,) = await _tags("classic")
    _HOOK_DATA.clear()
    client = make_logged_in(overrides={"models.Book": admin_class})
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(classic.id)]})
    assert response.status_code == 303 and _HOOK_DATA == [({}, False)]
    assert await _tag_names(book) == ["classic"]
    (entry,) = await _history(adapter, "models.Book", book.id)
    assert set(entry.changes[0].changes) == {"tags"}
    untouched = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(classic.id)]})
    assert untouched.status_code == 303 and _HOOK_DATA == [({}, False)]


async def test_the_panels_own_link_only_save_does_not_update_the_row(logged_in, book, monkeypatch):
    (classic,) = await _tags("classic")
    adapter = logged_in.devadmin.config.adapter

    async def no_update(obj, data):
        raise AssertionError("the row was updated")

    monkeypatch.setattr(adapter, "update", no_update)
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", str(classic.id)]})
    assert response.status_code == 303 and await _tag_names(book) == ["classic"]


async def test_a_service_save_whose_links_are_refused_keeps_the_object_and_says_so(make_logged_in, book, adapter, monkeypatch):
    (classic,) = await _tags("classic")
    client = make_logged_in(overrides={"models.Book": RecordingServiceBookAdmin})
    panel_adapter = client.devadmin.config.adapter

    async def refuse(*args, **kwargs):
        raise IntegrityError("link refused")

    monkeypatch.setattr(panel_adapter, "add_links", refuse)
    response = await post_form(
        client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Served", "tags": ["", str(classic.id)]}
    )
    assert response.status_code == 303
    flash = unescape((await client.get(f"{BOOK}/")).text)
    assert 'Book "Served" was changed, but its links could not be written: link refused' in flash
    assert (await Book.get(id=book.id)).title == "Served" and await _tag_names(book) == []
    (entry,) = await _history(adapter, "models.Book", book.id)
    assert set(entry.changes[0].changes) == {"title"}


def _nested(depth: int) -> list:
    value: list = []
    for _ in range(depth - 1):
        value = [value]
    return value


async def test_a_shown_keys_value_nested_very_deep_is_treated_as_absent(logged_in, book):
    (classic,) = await _tags("classic")
    deep = "[" * 20_000 + "]" * 20_000
    data = {**form_of(book), "tags": ["", str(classic.id)], "_shown.tags": deep}
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", data)
    assert response.status_code == 303 and await _tag_names(book) == ["classic"]


@pytest.mark.parametrize("depth", [101, 20_000])
async def test_typed_json_nested_too_deep_is_a_field_error(logged_in, book, depth):
    data = {**form_of(book), "meta": "[" * depth + "]" * depth}
    response = await post_form(logged_in, f"{BOOK}/{book.id}/", data)
    assert response.status_code == 400 and "JSON nested more than 100 levels deep cannot be saved." in response.text
    assert (await Book.get(id=book.id)).meta is None


async def test_typed_json_at_the_depth_limit_is_saved(logged_in, book):
    data = {**form_of(book), "meta": "[" * 100 + "]" * 100}
    assert (await post_form(logged_in, f"{BOOK}/{book.id}/", data)).status_code == 303
    assert (await Book.get(id=book.id)).meta == _nested(100)


async def test_a_row_holding_json_nested_too_deep_can_be_edited_deleted_and_restored(logged_in, book, adapter):
    await Book.filter(id=book.id).update(meta=_nested(600))
    stored = await Book.get(id=book.id)
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    assert page.status_code == 200
    data = {**rendered_form(page), "title": "Renamed"}
    assert (await post_form(logged_in, f"{BOOK}/{book.id}/", data)).status_code == 303
    (entry,) = await _history(adapter, "models.Book", book.id)
    change = entry.changes[0]
    assert set(change.changes) == {"title"} and change.snapshot["meta"]["too_deep"] == 100
    assert change.field_labels["meta"]["too_deep"] is True
    await Book.filter(id=book.id).update(meta=_nested(700))
    data = {**rendered_form(await logged_in.get(f"{BOOK}/{book.id}/")), "title": "Again"}
    assert (await post_form(logged_in, f"{BOOK}/{book.id}/", data)).status_code == 303
    second = (await _history(adapter, "models.Book", book.id))[0].changes[0]
    assert set(second.changes) == {"title"}
    assert (await post_form(logged_in, f"{BOOK}/{book.id}/delete", {})).status_code == 303
    assert not await Book.exists(id=book.id)
    deleted = (await _history(adapter, "models.Book", book.id))[0]
    history = unescape((await logged_in.get(f"{BOOK}/{book.id}/history")).text)
    assert "(nested too deep to record)" in history
    restore = f"{BOOK}/{book.id}/history/{deleted.action_id}/restore"
    page = unescape((await logged_in.get(restore)).text)
    assert "Nested too deeply, so its value was not stored" in page
    assert (await post_form(logged_in, restore, {})).status_code == 303
    assert (await Book.get(id=book.id)).meta is None and stored.meta is not None


async def test_a_change_of_a_json_value_nested_too_deep_is_recorded_without_its_values(logged_in, book, adapter):
    from devadmin import history

    await Book.filter(id=book.id).update(meta=_nested(600))
    obj = await Book.get(id=book.id)
    async with history.action(actor=None, summary="host") as act:
        before = history.snapshot(obj)
        obj.meta = _nested(650)
        await obj.save()
        await act.record_update(obj, before=before)
    (entry,) = await _history(adapter, "models.Book", book.id)
    change = entry.changes[0].changes["meta"]
    assert change["old"]["too_deep"] == 100 and change["old"]["digest"] != change["new"]["digest"]
    revert = f"{BOOK}/{book.id}/history/{entry.action_id}/revert"
    page = unescape((await logged_in.get(revert)).text)
    assert "Nested too deeply, so its old value was not stored." in page


def _sqlite_only():
    if connections.get("default").capabilities.dialect != "sqlite":
        pytest.skip("PostgreSQL json columns cannot hold NaN, Infinity or lone surrogates")


async def test_a_json_value_holding_nan_or_infinity_is_never_written_back_as_text(logged_in, book, adapter):
    from devadmin import history

    _sqlite_only()
    await Book.filter(id=book.id).update(meta=[float("nan"), float("inf"), float("-inf")])
    page = await logged_in.get(f"{BOOK}/{book.id}/")
    data = {**rendered_form(page), "title": "Renamed"}
    assert (await post_form(logged_in, f"{BOOK}/{book.id}/", data)).status_code == 303
    (renamed,) = await _history(adapter, "models.Book", book.id)
    assert set(renamed.changes[0].changes) == {"title"}
    assert renamed.changes[0].snapshot["meta"]["non_finite"] is True
    assert renamed.changes[0].field_labels["meta"]["non_finite"] is True
    obj = await Book.get(id=book.id)
    async with history.action(actor=None, summary="host") as act:
        before = history.snapshot(obj)
        obj.meta = [1]
        await obj.save()
        await act.record_update(obj, before=before)
    changed = (await _history(adapter, "models.Book", book.id))[0]
    revert = unescape((await logged_in.get(f"{BOOK}/{book.id}/history/{changed.action_id}/revert")).text)
    assert "Holds NaN or Infinity, so its old value was not stored." in revert
    assert "(holds NaN or Infinity; not recorded)" in revert and '"digest"' not in revert
    await Book.filter(id=book.id).update(meta=[float("nan")])
    assert (await post_form(logged_in, f"{BOOK}/{book.id}/delete", {})).status_code == 303
    deleted = (await _history(adapter, "models.Book", book.id))[0]
    restore = f"{BOOK}/{book.id}/history/{deleted.action_id}/restore"
    assert "Holds NaN or Infinity, so its value was not stored" in unescape((await logged_in.get(restore)).text)
    assert (await post_form(logged_in, restore, {})).status_code == 303
    assert (await Book.get(id=book.id)).meta is None


async def test_the_revert_page_shows_a_too_deep_value_as_on_the_history_page(logged_in, book, adapter):
    from devadmin import history

    await Book.filter(id=book.id).update(meta=_nested(300))
    obj = await Book.get(id=book.id)
    async with history.action(actor=None, summary="host") as act:
        before = history.snapshot(obj)
        obj.meta = [1]
        await obj.save()
        await act.record_update(obj, before=before)
    (entry,) = await _history(adapter, "models.Book", book.id)
    page = unescape((await logged_in.get(f"{BOOK}/{book.id}/history/{entry.action_id}/revert")).text)
    assert "(nested too deep to record)" in page and '"digest"' not in page and "too_deep" not in page


class MetaListBookAdmin(BookAdmin):
    list_display = ["id", "title", "meta"]


async def test_a_lone_surrogate_in_a_json_value_is_shown_replaced_and_kept(make_logged_in, book, adapter):
    _sqlite_only()
    client = make_logged_in(overrides={"models.Book": MetaListBookAdmin})
    await Book.filter(id=book.id).update(meta=["a\ud800b"])
    page = await client.get(f"{BOOK}/{book.id}/")
    assert page.status_code == 200 and "a�b" in page.text
    assert (await post_form(client, f"{BOOK}/{book.id}/", rendered_form(page))).status_code == 303
    assert await _history(adapter, "models.Book", book.id) == [] and (await Book.get(id=book.id)).meta == ["a\ud800b"]
    listing = await client.get(f"{BOOK}/")
    assert listing.status_code == 200 and "a\\ud800b" in listing.text
    export = await client.get(f"{BOOK}/export.csv")
    assert export.status_code == 200 and "a\\ud800b" in export.content.decode("utf-8-sig")
    data = {**rendered_form(page), "title": "Renamed"}
    assert (await post_form(client, f"{BOOK}/{book.id}/", data)).status_code == 303
    history = await client.get(f"{BOOK}/{book.id}/history")
    assert history.status_code == 200 and (await Book.get(id=book.id)).meta == ["a\ud800b"]
