import re
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from html import unescape

import pytest
from tortoise import connections
from tortoise.transactions import in_transaction

from devadmin import ModelAdmin
from devadmin.adapters.base import Filter
from devadmin.history.records import ActionRecord, ChangeRecord
from tests.app.admin import BookAdmin
from tests.app.kinds import Gadget, Node, Preset
from tests.app.models import Account, Author, Book, Review, Status
from tests.conftest import form_of, post_form
from tests.test_web_history import entries_of

BOOK = "/dev-admin/m/models.Book"
AUTHOR = "/dev-admin/m/models.Author"
SECURITY_CSP = "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'"


def _undo(model_path: str, pk, action_id, kind: str) -> str:
    return f"{model_path}/{pk}/history/{action_id}/{kind}"


async def _latest(adapter):
    return (await adapter.history.recent(0, 1))[0]


async def _change_book(client, book, **values):
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), **values})
    assert response.status_code == 303, response.text
    return await Book.get(id=book.id)


async def _delete(client, path: str, pk) -> None:
    response = await post_form(client, f"{path}/{pk}/delete", {})
    assert response.status_code == 303, response.text


def _text(page) -> str:
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", page.text)).split())


def _no_inline_code(page) -> None:
    assert "style=" not in page.text and "<script>" not in page.text and " on" + "click" not in page.text
    assert page.headers["content-security-policy"] == SECURITY_CSP


# Revert


async def test_revert_writes_back_the_old_value_and_records_it(logged_in, book, adapter):
    await _change_book(logged_in, book, title="New")
    changed = await _latest(adapter)
    page = await logged_in.get(_undo(BOOK, book.id, changed.action_id, "revert"))
    assert page.status_code == 200
    _no_inline_code(page)
    text = _text(page)
    assert "Title New Old Will be written." in text and "Yes, revert" in text
    response = await post_form(logged_in, _undo(BOOK, book.id, changed.action_id, "revert"), {})
    assert response.status_code == 303 and response.headers["location"] == f"{BOOK}/{book.id}/history"
    assert (await Book.get(id=book.id)).title == "Old"
    reverted = await _latest(adapter)
    assert reverted.kind == "update" and reverted.source == "panel"
    assert reverted.meta["revert"]["action"] == changed.action_id
    assert reverted.meta["revert"]["model"] == "models.Book" and reverted.meta["revert"]["pk"] == str(book.id)
    assert reverted.changes[0].changes == {"title": {"old": "New", "new": "Old"}}


async def test_the_history_page_offers_revert_and_shows_the_revert(logged_in, book, adapter):
    await _change_book(logged_in, book, title="New")
    changed = await _latest(adapter)
    history = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert f'href="{_undo(BOOK, book.id, changed.action_id, "revert")}"' in history.text
    await post_form(logged_in, _undo(BOOK, book.id, changed.action_id, "revert"), {})
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    entries = entries_of(page)
    assert entries[0]["entry-kind"] == "revert"
    assert entries[0]["entry-summary"].startswith(f"Reverts the change of action #{changed.action_id} of ")
    assert f'href="#action-{changed.action_id}"' in page.text and f'id="action-{changed.action_id}"' in page.text
    recent = await logged_in.get("/dev-admin/history")
    assert entries_of(recent)[0]["entry-kind"] == "revert"
    assert "kind-revert" in recent.text


async def test_a_field_that_already_has_its_old_value_is_left_out(logged_in, book, adapter):
    await _change_book(logged_in, book, title="New")
    changed = await _latest(adapter)
    await Book.filter(id=book.id).update(title="Old")
    page = await logged_in.get(_undo(BOOK, book.id, changed.action_id, "revert"))
    text = _text(page)
    assert "It already has this value." in text and "Yes, revert" not in text and "Nothing can be reverted" in text
    response = await post_form(logged_in, _undo(BOOK, book.id, changed.action_id, "revert"), {})
    assert response.status_code == 303
    assert len(await adapter.history.recent(0, 10)) == 1


class _ReadOnlyIsbnAdmin(BookAdmin):
    readonly_fields = ["isbn"]


async def _insert(adapter, changes: list[ChangeRecord], kind="update", source="panel", meta=None) -> int:
    action = ActionRecord(
        actor_id=None, actor_repr="system", kind=kind, summary="", source=source, ip=None, meta=meta or {}
    )
    return await adapter.history.insert(action, changes)


async def test_sensitive_read_only_and_removed_fields_are_left_out(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": _ReadOnlyIsbnAdmin})
    action_id = await _insert(adapter, [ChangeRecord(
        model_key="models.Book",
        object_pk=str(book.id),
        object_repr="Old",
        op="update",
        changes={
            "id": {"old": 99, "new": book.id},
            "title": {"old": "Older", "new": "Old"},
            "isbn": {"old": "0", "new": "1"},
            "status": {"changed": True},
            "legacy": {"old": "kept", "new": "gone"},
        },
        snapshot={},
        field_labels={
            "id": {"label": "Id", "type": "int"},
            "title": {"label": "Title", "type": "str"},
            "isbn": {"label": "Isbn", "type": "str"},
            "status": {"label": "Status", "type": "enum", "sensitive": True},
            "legacy": {"label": "Legacy", "type": "str"},
        },
    )])
    page = await client.get(_undo(BOOK, book.id, action_id, "revert"))
    text = _text(page)
    assert "Title Old Older Will be written." in text
    assert "Id " + str(book.id) + " 99 Read-only here" in text
    assert "Isbn 1 0 Read-only here" in text
    assert "Status not stored Sensitive: its values are never stored." in text
    assert "Legacy (removed) kept This field no longer exists." in text
    response = await post_form(client, _undo(BOOK, book.id, action_id, "revert"), {})
    assert response.status_code == 303
    saved = await Book.get(id=book.id)
    assert (saved.id, saved.title, saved.isbn, saved.status) == (book.id, "Older", "1", Status.draft)


async def test_a_foreign_key_whose_old_target_is_gone_is_refused(logged_in, book, author, adapter):
    other = await Author.create(name="Other")
    await _change_book(logged_in, book, author=str(other.id))
    changed = await _latest(adapter)
    await Author.filter(id=author.id).delete()
    page = await logged_in.get(_undo(BOOK, book.id, changed.action_id, "revert"))
    assert f"The row it refers to (#{author.id}) does not exist." in _text(page)
    assert "Yes, revert" not in page.text
    response = await post_form(logged_in, _undo(BOOK, book.id, changed.action_id, "revert"), {})
    assert response.status_code == 400 and "Nothing was written." in response.text
    assert (await Book.get(id=book.id)).author_id == other.id
    assert len(await adapter.history.recent(0, 10)) == 1


async def test_a_unique_value_now_taken_is_refused_and_nothing_is_written(logged_in, book, author, adapter):
    await _change_book(logged_in, book, isbn="9", title="New")
    changed = await _latest(adapter)
    await Book.create(title="Taker", isbn="1", price=1, status="draft", author=author)
    response = await post_form(logged_in, _undo(BOOK, book.id, changed.action_id, "revert"), {})
    assert response.status_code == 400
    assert "Another row already has this value." in _text(response)
    saved = await Book.get(id=book.id)
    assert (saved.title, saved.isbn) == ("New", "9")


async def test_an_object_changed_again_shows_the_current_value_and_reverts_that_entry(logged_in, book, adapter):
    await _change_book(logged_in, book, title="New", isbn="5")
    first = await _latest(adapter)
    await _change_book(logged_in, await Book.get(id=book.id), title="Newer")
    page = await logged_in.get(_undo(BOOK, book.id, first.action_id, "revert"))
    text = _text(page)
    assert "Title Newer Old Will be written." in text and "Isbn 5 1 Will be written." in text
    await post_form(logged_in, _undo(BOOK, book.id, first.action_id, "revert"), {})
    saved = await Book.get(id=book.id)
    assert (saved.title, saved.isbn) == ("Old", "1")


@pytest.mark.parametrize("moment", [
    datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
    datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
    datetime(2026, 3, 29, 1, 0, 0, 250000, tzinfo=UTC),
])
async def test_a_date_time_is_reverted_to_the_same_instant_in_any_zone(make_kinds_logged_in, adapter, moment):
    client = make_kinds_logged_in(timezone="Europe/Berlin")
    gadget = await Gadget.create(code="g", happened_at=moment)
    history = client.devadmin.history
    async with history.action(actor=None, summary="", kind="update", source="code") as act:
        before = history.snapshot(gadget)
        gadget.happened_at = datetime(2027, 1, 1, tzinfo=UTC)
        await gadget.save()
        await act.record_update(gadget, before=before)
    changed = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Gadget", gadget.id, changed.action_id, "revert")
    assert "Will be written." in _text(await client.get(path))
    response = await post_form(client, path, {})
    assert response.status_code == 303, response.text
    assert (await Gadget.get(id=gadget.id)).happened_at == moment
    assert (await _latest(adapter)).changes[0].changes["happened_at"]["new"] == moment.isoformat()


class _NoChangeBookAdmin(BookAdmin):
    def has_change_permission(self, request, obj=None):
        return False


async def test_revert_needs_change_permission(make_logged_in, book, adapter):
    client = make_logged_in()
    await _change_book(client, book, title="New")
    changed = await _latest(adapter)
    limited = make_logged_in(overrides={"models.Book": _NoChangeBookAdmin})
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    assert (await limited.get(path)).status_code == 404
    assert (await post_form(limited, path, {})).status_code == 403
    assert "/revert" not in (await limited.get(f"{BOOK}/{book.id}/history")).text
    assert (await Book.get(id=book.id)).title == "New"


async def test_revert_is_refused_on_a_read_only_model(make_logged_in, book, adapter):
    await _change_book(make_logged_in(), book, title="New")
    changed = await _latest(adapter)
    client = make_logged_in(read_only_models=["models.Book"])
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    assert (await client.get(path)).status_code == 404
    assert (await post_form(client, path, {})).status_code == 403
    assert "/revert" not in (await client.get(f"{BOOK}/{book.id}/history")).text


class _ScopedBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        return [Filter("title", "eq", "Visible")]


async def test_revert_of_a_row_outside_the_scope_is_404(make_logged_in, book, adapter):
    await _change_book(make_logged_in(), book, title="New")
    changed = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": _ScopedBookAdmin})
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    assert (await client.get(path)).status_code == 404
    assert (await post_form(client, path, {})).status_code == 404
    assert (await Book.get(id=book.id)).title == "New"


async def test_an_entry_of_another_object_or_kind_is_404(logged_in, book, other_book, adapter):
    await _change_book(logged_in, book, title="New")
    changed = await _latest(adapter)
    for path in (
        _undo(BOOK, other_book.id, changed.action_id, "revert"),
        _undo(AUTHOR, book.author_id, changed.action_id, "revert"),
        _undo(BOOK, book.id, changed.action_id + 1, "revert"),
        _undo(BOOK, book.id, "x1", "revert"),
        _undo(BOOK, book.id, "１", "revert"),
        _undo(BOOK, book.id, changed.action_id, "restore"),
    ):
        assert (await logged_in.get(path)).status_code == 404, path
        assert (await post_form(logged_in, path, {})).status_code == 404, path
    assert (await Book.get(id=other_book.id)).title == "Other"


async def test_revert_needs_the_csrf_token(logged_in, book, adapter):
    await _change_book(logged_in, book, title="New")
    changed = await _latest(adapter)
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    assert (await logged_in.post(path, data={})).status_code == 403
    assert (await logged_in.post(path, data={"_csrf": "wrong"})).status_code == 403
    assert (await Book.get(id=book.id)).title == "New"


async def test_markup_is_escaped_on_the_revert_page(logged_in, book, adapter):
    evil = "<script>alert(1)</script>"
    await _change_book(logged_in, book, title=evil)
    changed = await _latest(adapter)
    page = await logged_in.get(_undo(BOOK, book.id, changed.action_id, "revert"))
    assert evil not in page.text and "&lt;script&gt;" in page.text


_SAVED: list[dict] = []


class _SavingBookAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        _SAVED.append(dict(data))
        await Book.filter(id=obj.id).update(**data)
        return obj


async def test_revert_goes_through_the_save_hook(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": _SavingBookAdmin})
    _SAVED.clear()
    await _change_book(client, book, title="New")
    changed = await _latest(adapter)
    await post_form(client, _undo(BOOK, book.id, changed.action_id, "revert"), {})
    assert _SAVED[-1] == {"title": "Old"}
    assert (await Book.get(id=book.id)).title == "Old"
    assert (await _latest(adapter)).meta["revert"]["action"] == changed.action_id


# Restore


async def test_restore_creates_the_row_again_with_its_key(logged_in, book, adapter):
    await book.fetch_related("author")
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    assert page.status_code == 200
    _no_inline_code(page)
    text = _text(page)
    assert f"Id {book.id} The original key." in text and "Title Old" in text and "Isbn 1" in text
    assert "No other rows were changed by that action." in text
    assert "Tags (none)" in text and "not recorded" not in text
    response = await post_form(logged_in, path, {})
    assert response.status_code == 303 and response.headers["location"] == f"{BOOK}/{book.id}/"
    restored = await Book.get(id=book.id)
    assert (restored.title, restored.isbn, restored.price, restored.author_id) == ("Old", "1", Decimal("1"), book.author_id)
    created = await _latest(adapter)
    assert created.kind == "create" and created.meta["restore"]["action"] == deleted.action_id
    assert [(change.model_key, change.object_pk, change.op) for change in created.changes] == [
        ("models.Book", str(book.id), "create")
    ]


async def test_the_history_shows_the_whole_life_after_a_restore(logged_in, book, adapter):
    await _change_book(logged_in, book, title="New")
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    history = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert f'href="{_undo(BOOK, book.id, deleted.action_id, "restore")}"' in history.text
    assert "/revert" not in history.text
    recent = await logged_in.get("/dev-admin/history")
    assert f'href="{_undo(BOOK, book.id, deleted.action_id, "restore")}"' in recent.text
    await post_form(logged_in, _undo(BOOK, book.id, deleted.action_id, "restore"), {})
    entries = entries_of(await logged_in.get(f"{BOOK}/{book.id}/history"))
    assert [entry["entry-kind"] for entry in entries] == ["restore", "delete", "update"]
    assert entries[0]["entry-summary"].startswith(f"Restores what action #{deleted.action_id} of ")
    recent = await logged_in.get("/dev-admin/history")
    assert f'{deleted.action_id}/restore"' not in recent.text


async def test_restore_brings_back_cascaded_rows_and_cleared_references(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    books = sorted(await Book.filter(author_id=author.id).values_list("id", flat=True))
    reviews = {review.id: review.book_id for review in await Review.all()}
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    text = _text(page)
    assert "Also restore the 3 rows removed with it and put back the 2 references to them that were cleared" in text
    assert 'name="_related" value="1" checked' in page.text and "Books (3)" in text
    assert "_others" not in page.text and "Removed with it" in text
    response = await post_form(logged_in, path, {"_related": "1"})
    assert response.status_code == 303, response.text
    assert await Author.filter(id=author.id).exists()
    assert sorted(await Book.filter(author_id=author.id).values_list("id", flat=True)) == books
    assert {review.id: review.book_id for review in await Review.all()} == reviews
    created = await _latest(adapter)
    assert sorted((change.model_key, change.op) for change in created.changes) == (
        [("models.Author", "create")] + [("models.Book", "create")] * 3 + [("models.Review", "update")] * 2
    )
    assert created.changes[0].model_key == "models.Author"


async def test_unchecked_restores_only_the_row(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    response = await post_form(logged_in, _undo(AUTHOR, author.id, deleted.action_id, "restore"), {})
    assert response.status_code == 303
    assert await Author.filter(id=author.id).exists()
    assert await Book.filter(author_id=author.id).count() == 0
    assert await Review.filter(book_id__isnull=False).count() == 0
    assert [change.op for change in (await _latest(adapter)).changes] == ["create"]


async def test_a_cascaded_row_alone_needs_its_parent(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    book_id = (await Book.filter(author_id=author.id).order_by("id").first()).id
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    page = await logged_in.get(_undo(BOOK, book_id, deleted.action_id, "restore"))
    text = _text(page)
    assert f"The row it refers to (#{author.id}) does not exist. It was deleted by the same action: restore author Reviewed first." in text
    assert f'<a href="{_undo(AUTHOR, author.id, deleted.action_id, "restore")}">Restore author Reviewed first</a>' in page.text
    assert "Yes, restore" not in page.text and "checked" not in page.text
    response = await post_form(logged_in, _undo(BOOK, book_id, deleted.action_id, "restore"), {})
    assert response.status_code == 400 and "Nothing was restored:" in response.text
    response = await post_form(logged_in, _undo(BOOK, book_id, deleted.action_id, "restore"), {"_related": "1"})
    assert response.status_code == 400 and not await Book.filter(id=book_id).exists()
    response = await post_form(logged_in, _undo(BOOK, book_id, deleted.action_id, "restore"), {"_related": "1", "_others": "1"})
    assert response.status_code == 303
    assert await Author.filter(id=author.id).exists() and await Book.filter(author_id=author.id).count() == 3


async def test_a_self_referencing_tree_is_restored_parents_first(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    leaf = await Node.create(name="leaf", parent=child)
    looped = await Node.create(name="looped")
    looped.parent_id = looped.id
    await looped.save()
    await _delete(client, "/dev-admin/m/kinds.Node", root.id)
    deleted = await _latest(adapter)
    response = await post_form(client, _undo("/dev-admin/m/kinds.Node", leaf.id, deleted.action_id, "restore"), {"_others": "1"})
    assert response.status_code == 303, response.text
    rows = {node.id: (node.name, node.parent_id) for node in await Node.all()}
    assert rows == {
        root.id: ("root", None), child.id: ("child", root.id), leaf.id: ("leaf", child.id), looped.id: ("looped", looped.id)
    }
    await _delete(client, "/dev-admin/m/kinds.Node", looped.id)
    deleted = await _latest(adapter)
    assert (await post_form(client, _undo("/dev-admin/m/kinds.Node", looped.id, deleted.action_id, "restore"), {})).status_code == 303
    assert (await Node.get(id=looped.id)).parent_id == looped.id


async def test_rows_that_refer_to_each_other_are_restored(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    first = await Node.create(name="first")
    second = await Node.create(name="second", parent=first)
    first.parent_id = second.id
    await first.save()
    await _delete(client, "/dev-admin/m/kinds.Node", first.id)
    deleted = await _latest(adapter)
    assert {change.object_pk for change in deleted.changes} == {str(first.id), str(second.id)}
    response = await post_form(client, _undo("/dev-admin/m/kinds.Node", first.id, deleted.action_id, "restore"), {"_related": "1"})
    assert response.status_code == 303, response.text
    assert {node.id: node.parent_id for node in await Node.all()} == {first.id: second.id, second.id: first.id}
    created = await _latest(adapter)
    assert {change.object_pk: change.snapshot["parent"]["pk"] for change in created.changes} == {
        str(first.id): second.id, str(second.id): first.id
    }


async def test_restore_of_a_key_that_exists_again_is_404(logged_in, book, author, adapter):
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    await Book.create(id=book.id, title="Again", isbn="7", price=1, status="draft", author=author)
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    assert page.status_code == 404
    assert "A row with this key exists again, so there is nothing to restore." in _text(page)
    assert f'<a href="{BOOK}/{book.id}/">Open book Again</a>' in page.text
    response = await post_form(logged_in, path, {})
    assert response.status_code == 303 and response.headers["location"] == f"{BOOK}/{book.id}/"
    flash = await logged_in.get(response.headers["location"])
    assert 'Book "Again" already exists, so nothing was restored.' in unescape(flash.text)
    assert (await Book.get(id=book.id)).title == "Again"
    assert (await _latest(adapter)).action_id == deleted.action_id


async def test_a_related_row_whose_key_exists_again_refuses_the_related_restore(
    logged_in, author_with_books_and_reviews, adapter
):
    author = author_with_books_and_reviews
    book = await Book.filter(author_id=author.id).order_by("id").first()
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    other = await Author.create(name="Other")
    await Book.create(id=book.id, title="Again", isbn="again", price=1, status="draft", author=other)
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    assert f"A row with the key {book.id} exists again." in _text(page)
    assert 'name="_related" value="1">' in page.text
    assert (await post_form(logged_in, path, {"_related": "1"})).status_code == 400
    assert (await post_form(logged_in, path, {})).status_code == 303


async def test_restore_is_refused_when_a_unique_value_is_taken(logged_in, book, author, adapter):
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    await Book.create(title="Taker", isbn="1", price=1, status="draft", author=author)
    response = await post_form(logged_in, _undo(BOOK, book.id, deleted.action_id, "restore"), {})
    assert response.status_code == 400 and "Isbn: Another row already has this value." in _text(response)
    assert not await Book.filter(id=book.id).exists()


async def test_restore_is_refused_when_a_foreign_key_target_is_gone(logged_in, book, author, adapter):
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    await Author.filter(id=author.id).delete()
    response = await post_form(logged_in, _undo(BOOK, book.id, deleted.action_id, "restore"), {})
    assert response.status_code == 400
    assert f"Author: The row it refers to (#{author.id}) does not exist." in _text(response)
    assert not await Book.filter(id=book.id).exists()


async def test_restore_is_refused_when_a_stored_field_no_longer_exists(logged_in, book, adapter):
    action_id = await _insert(adapter, [ChangeRecord(
        model_key="models.Book", object_pk="77", object_repr="Ghost", op="delete", changes={},
        snapshot={"id": 77, "title": "Ghost", "isbn": "g", "price": "1.00", "status": {"value": "draft", "label": "draft"},
                  "published_on": None, "meta": None, "author": {"pk": book.author_id, "repr": "Leo"}, "publisher": None,
                  "legacy": "x"},
        field_labels={"legacy": {"label": "Legacy", "type": "str"}},
    )], kind="delete")
    response = await post_form(logged_in, _undo(BOOK, 77, action_id, "restore"), {})
    assert response.status_code == 400 and "Legacy: This field no longer exists." in _text(response)
    assert not await Book.filter(id=77).exists()


async def test_a_stored_value_that_no_longer_validates_is_refused(logged_in, book, adapter):
    action_id = await _insert(adapter, [ChangeRecord(
        model_key="models.Book", object_pk="78", object_repr="Bad", op="delete", changes={},
        snapshot={"id": 78, "title": "Bad", "isbn": "x" * 30, "price": "1.00", "status": {"value": "gone", "label": "gone"},
                  "author": {"pk": book.author_id, "repr": "Leo"}},
        field_labels={},
    )], kind="delete")
    text = _text(await post_form(logged_in, _undo(BOOK, 78, action_id, "restore"), {}))
    assert "Isbn: At most 20 characters." in text and "Status: Not a valid choice." in text
    assert not await Book.filter(id=78).exists()


async def test_sensitive_fields_get_their_default_or_stay_empty(logged_in, adapter):
    account = await Account.create(email="gone@b.uz", password_hash="hash:x", api_token="t", is_superuser=True)
    await _delete(logged_in, "/dev-admin/m/models.Account", account.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/models.Account", account.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    text = _text(page)
    assert "Password hash not stored Sensitive, so its value was not stored; it is left empty." in text
    assert "hash:x" not in page.text and 'value="t"' not in page.text
    assert (await post_form(logged_in, path, {})).status_code == 303
    restored = await Account.get(id=account.id)
    assert (restored.email, restored.password_hash, restored.api_token, restored.is_superuser) == ("gone@b.uz", None, None, True)


REQUIRED_UNSTORED = "Sensitive, so its value was not stored, and the field is required and has no default."


async def test_a_required_sensitive_field_refuses_the_restore_and_no_value_is_taken(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(sensitive_patterns=("password", "hash", "token", "state", "note"))
    preset = await Preset.create(state="done", note="secret note")
    await _delete(client, "/dev-admin/m/kinds.Preset", preset.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Preset", preset.id, deleted.action_id, "restore")
    page = await client.get(path)
    text = _text(page)
    assert "State not stored Sensitive, so its value was not stored; it gets its default." in text
    assert f"Note: {REQUIRED_UNSTORED}" in text
    assert 'name="note"' not in page.text and "secret note" not in page.text and "Yes, restore" not in page.text
    response = await post_form(client, path, {"note": "typed"})
    assert response.status_code == 400 and f"Note: {REQUIRED_UNSTORED}" in _text(response)
    assert not await Preset.filter(id=preset.id).exists()


async def test_a_required_unstored_field_of_a_related_row_refuses_the_related_restore(
    make_logged_in, author_with_books_and_reviews, adapter
):
    client = make_logged_in(overrides={}, sensitive_patterns=("password", "hash", "token", "isbn"))
    author = author_with_books_and_reviews
    await _delete(client, AUTHOR, author.id)
    deleted = await _latest(adapter)
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    page = await client.get(path)
    assert f"Isbn: {REQUIRED_UNSTORED}" in _text(page)
    assert 'name="_related" value="1">' in page.text
    response = await post_form(client, path, {"_related": "1", "isbn": "typed"})
    assert response.status_code == 400 and not await Author.filter(id=author.id).exists()
    assert (await post_form(client, path, {})).status_code == 303
    assert await Author.filter(id=author.id).exists() and not await Book.filter(author_id=author.id).exists()


class _NoAddBookAdmin(BookAdmin):
    def has_add_permission(self, request):
        return False


async def test_restore_needs_add_permission(make_logged_in, book, adapter):
    await _delete(make_logged_in(), BOOK, book.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": _NoAddBookAdmin})
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    assert (await client.get(path)).status_code == 404
    assert (await post_form(client, path, {})).status_code == 403
    assert "/restore" not in (await client.get(f"{BOOK}/{book.id}/history")).text
    assert "/restore" not in (await client.get("/dev-admin/history")).text
    assert not await Book.filter(id=book.id).exists()


async def test_restore_is_refused_on_a_read_only_model(make_logged_in, book, adapter):
    await _delete(make_logged_in(), BOOK, book.id)
    deleted = await _latest(adapter)
    client = make_logged_in(read_only_models=["models.Book"])
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    assert (await client.get(path)).status_code == 404
    assert (await post_form(client, path, {})).status_code == 403


class _ViewRuleBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return True


@pytest.mark.parametrize("admin_class", [_ScopedBookAdmin, _ViewRuleBookAdmin])
async def test_restore_is_404_for_an_admin_with_object_rules(make_logged_in, book, adapter, admin_class):
    await _delete(make_logged_in(), BOOK, book.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": admin_class})
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    assert (await client.get(path)).status_code == 404
    assert (await post_form(client, path, {})).status_code == 404
    assert "/restore" not in (await client.get("/dev-admin/history")).text
    assert not await Book.filter(id=book.id).exists()


async def test_a_restore_entry_of_another_object_is_404(logged_in, book, other_book, adapter):
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    await _change_book(logged_in, other_book, title="Changed")
    changed = await _latest(adapter)
    for path in (
        _undo(BOOK, other_book.id, deleted.action_id, "restore"),
        _undo(BOOK, 999, deleted.action_id, "restore"),
        _undo(AUTHOR, book.id, deleted.action_id, "restore"),
        _undo(BOOK, other_book.id, changed.action_id, "restore"),
        _undo(BOOK, book.id, deleted.action_id, "revert"),
    ):
        assert (await logged_in.get(path)).status_code == 404, path
        assert (await post_form(logged_in, path, {})).status_code == 404, path
    assert not await Book.filter(id=book.id).exists()


async def test_restore_needs_the_csrf_token(logged_in, book, adapter):
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    assert (await logged_in.post(_undo(BOOK, book.id, deleted.action_id, "restore"), data={})).status_code == 403
    assert not await Book.filter(id=book.id).exists()


class _SavingAuthorAdmin(ModelAdmin):
    async def save_model(self, request, obj, data, is_new):
        return await Author.create(**data)


async def test_a_model_with_its_own_save_model_is_not_offered_for_restore(make_logged_in, author, adapter):
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Author": _SavingAuthorAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    assert (await client.get(path)).status_code == 404
    assert (await post_form(client, path, {})).status_code == 404
    assert "/restore" not in (await client.get(f"{AUTHOR}/{author.id}/history")).text
    assert "/restore" not in (await client.get("/dev-admin/history")).text
    assert not await Author.filter(id=author.id).exists()


class _SavingBooksAdmin(BookAdmin):
    async def save_model(self, request, obj, data, is_new):
        return await Book.create(**data)


async def test_related_rows_saved_by_their_own_save_model_refuse_the_related_restore(
    make_logged_in, author_with_books_and_reviews, adapter
):
    author = author_with_books_and_reviews
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": _SavingBooksAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    page = await client.get(path)
    assert "Books are saved by their own save_model, which cannot be given the key to restore." in _text(page)
    assert 'name="_related" value="1">' in page.text
    assert (await post_form(client, path, {"_related": "1"})).status_code == 400
    assert not await Author.filter(id=author.id).exists()
    assert (await post_form(client, path, {})).status_code == 303
    assert await Author.filter(id=author.id).exists() and not await Book.filter(author_id=author.id).exists()


async def test_a_restored_row_can_be_deleted_and_restored_again(logged_in, book, adapter):
    await _delete(logged_in, BOOK, book.id)
    first = await _latest(adapter)
    await post_form(logged_in, _undo(BOOK, book.id, first.action_id, "restore"), {})
    await _delete(logged_in, BOOK, book.id)
    second = await _latest(adapter)
    assert (await post_form(logged_in, _undo(BOOK, book.id, second.action_id, "restore"), {})).status_code == 303
    assert (await Book.get(id=book.id)).title == "Old"
    entries = entries_of(await logged_in.get(f"{BOOK}/{book.id}/history"))
    assert [entry["entry-kind"] for entry in entries] == ["restore", "delete", "restore", "delete"]


async def test_markup_is_escaped_on_the_restore_page(logged_in, author, adapter):
    evil = "<script>alert(1)</script>"
    book = await Book.create(title=evil, isbn="e", price=1, status="draft", author=author)
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    page = await logged_in.get(_undo(BOOK, book.id, deleted.action_id, "restore"))
    assert evil not in page.text and "&lt;script&gt;" in page.text


async def test_restore_writes_the_stored_date_times(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(timezone="Asia/Tashkent")
    moment = datetime(2026, 10, 25, 1, 30, 0, 250000, tzinfo=UTC)
    gadget = await Gadget.create(code="g", happened_at=moment, count=3)
    created_at = (await Gadget.get(id=gadget.id)).created_at
    await _delete(client, "/dev-admin/m/kinds.Gadget", gadget.id)
    deleted = await _latest(adapter)
    response = await post_form(client, _undo("/dev-admin/m/kinds.Gadget", gadget.id, deleted.action_id, "restore"), {})
    assert response.status_code == 303, response.text
    restored = await Gadget.get(id=gadget.id)
    assert (restored.happened_at, restored.created_at, restored.count, restored.code) == (moment, created_at, 3, "g")


@pytest.mark.postgres
async def test_postgres_inserts_after_a_restore_get_new_keys(logged_in, author, adapter):
    books = [await Book.create(title=f"B{n}", isbn=f"pg{n}", price=1, status="draft", author=author) for n in range(3)]
    await _delete(logged_in, BOOK, books[1].id)
    deleted = await _latest(adapter)
    assert (await post_form(logged_in, _undo(BOOK, books[1].id, deleted.action_id, "restore"), {})).status_code == 303
    fresh = await Book.create(title="Fresh", isbn="pg-fresh", price=1, status="draft", author=author)
    assert fresh.id == books[2].id + 1


@pytest.mark.postgres
async def test_postgres_a_sequence_behind_the_restored_key_is_moved_on(logged_in, author, adapter):
    book = await Book.create(title="Ahead", isbn="pg-ahead", price=1, status="draft", author=author)
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    connection = connections.get("default")
    await connection.execute_script("SELECT setval(pg_get_serial_sequence('\"book\"', 'id'), 1, false)")
    assert (await post_form(logged_in, _undo(BOOK, book.id, deleted.action_id, "restore"), {})).status_code == 303
    fresh = await Book.create(title="Fresh", isbn="pg-fresh", price=1, status="draft", author=author)
    assert fresh.id == book.id + 1
    assert (await Book.create(title="Next", isbn="pg-next", price=1, status="draft", author=author)).id == book.id + 2


async def test_a_value_stored_before_the_field_became_sensitive_is_never_shown_or_written(logged_in, superuser, adapter):
    account = await Account.create(email="x@b.uz", password_hash="hash:new")
    action_id = await _insert(adapter, [ChangeRecord(
        model_key="models.Account", object_pk=str(account.id), object_repr="x@b.uz", op="update",
        changes={"password_hash": {"old": "hash:leak", "new": "hash:new"}, "email": {"old": "y@b.uz", "new": "x@b.uz"}},
        snapshot={}, field_labels={"password_hash": {"label": "Password hash", "type": "str"}},
    )])
    path = _undo("/dev-admin/m/models.Account", account.id, action_id, "revert")
    page = await logged_in.get(path)
    assert "hash:leak" not in page.text and "hash:new" not in page.text
    assert "Password hash not stored Sensitive: its values are never stored." in _text(page)
    assert (await post_form(logged_in, path, {})).status_code == 303
    saved = await Account.get(id=account.id)
    assert (saved.email, saved.password_hash) == ("y@b.uz", "hash:new")
    restored_id = await _insert(adapter, [ChangeRecord(
        model_key="models.Account", object_pk="90", object_repr="z@b.uz", op="delete", changes={},
        snapshot={"id": 90, "email": "z@b.uz", "password_hash": "hash:leak", "is_superuser": True, "is_active": True,
                  "api_token": "leak-token"},
        field_labels={},
    )], kind="delete")
    path = _undo("/dev-admin/m/models.Account", 90, restored_id, "restore")
    page = await logged_in.get(path)
    assert "leak" not in page.text
    assert (await post_form(logged_in, path, {})).status_code == 303
    restored = await Account.get(id=90)
    assert (restored.password_hash, restored.api_token, restored.is_superuser) == (None, None, True)
    assert "leak" not in str((await _latest(adapter)).changes[0].snapshot)


async def test_a_required_field_missing_from_the_stored_row_refuses_the_restore(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    action_id = await _insert(adapter, [ChangeRecord(
        model_key="kinds.Preset", object_pk="12", object_repr="Preset #12", op="delete", changes={},
        snapshot={"id": 12, "state": "done"}, field_labels={},
    )], kind="delete")
    path = _undo("/dev-admin/m/kinds.Preset", 12, action_id, "restore")
    page = await client.get(path)
    text = _text(page)
    assert "Note: Not in the stored row, and the field is required and has no default." in text
    assert "Serial Not in the stored row; it gets its default." in text and 'name="note"' not in page.text
    assert (await post_form(client, path, {"note": "given"})).status_code == 400
    assert not await Preset.filter(id=12).exists()


class _NoAddBooksAdmin(BookAdmin):
    def has_add_permission(self, request):
        return False


async def test_related_rows_of_a_model_the_user_may_not_add_to_are_refused(make_logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": _NoAddBooksAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    text = _text(await client.get(path))
    assert "Restoring it with the rows removed with it is not possible:" in text
    assert "You are not allowed to add books." in text
    response = await post_form(client, path, {"_related": "1"})
    assert response.status_code == 400 and not await Author.filter(id=author.id).exists()
    assert (await post_form(client, path, {})).status_code == 303
    assert await Author.filter(id=author.id).exists() and not await Book.filter(author_id=author.id).exists()


async def test_a_reference_set_again_since_is_skipped(logged_in, author_with_books_and_reviews, author, adapter):
    writer = author_with_books_and_reviews
    reviews = await Review.all().order_by("id")
    await _delete(logged_in, AUTHOR, writer.id)
    deleted = await _latest(adapter)
    other = await Book.create(title="Elsewhere", isbn="else", price=1, status="draft", author=author)
    await Review.filter(id=reviews[0].id).update(book_id=other.id)
    path = _undo(AUTHOR, writer.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    text = _text(page)
    assert "Skipped: it has been set again since." in text and "Will be put back." in text
    assert "put back the reference to them that was cleared" in text
    assert (await post_form(logged_in, path, {"_related": "1"})).status_code == 303
    assert (await Review.get(id=reviews[0].id)).book_id == other.id
    assert (await Review.get(id=reviews[1].id)).book_id == reviews[1].book_id


async def test_recent_actions_offer_restore_only_for_rows_that_are_gone(logged_in, book, other_book, author, adapter):
    await _delete(logged_in, BOOK, book.id)
    first = await _latest(adapter)
    await _delete(logged_in, BOOK, other_book.id)
    second = await _latest(adapter)
    await Book.create(id=other_book.id, title="Back", isbn="b", price=1, status="draft", author=author)
    recent = await logged_in.get("/dev-admin/history")
    assert f'href="{_undo(BOOK, book.id, first.action_id, "restore")}"' in recent.text
    assert f"{second.action_id}/restore" not in recent.text
    assert "/restore" not in (await logged_in.get("/dev-admin/")).text


async def test_a_database_refusal_during_restore_rolls_everything_back(logged_in, author_with_books_and_reviews, adapter, monkeypatch):
    from tortoise.exceptions import IntegrityError

    author = author_with_books_and_reviews
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    original = type(adapter).restore_many
    calls = []

    async def failing(self, model, rows):
        calls.append(model)
        if model is Book:
            await original(self, model, rows[:1])
            raise IntegrityError("UNIQUE constraint failed: book.isbn")
        return await original(self, model, rows)

    monkeypatch.setattr(type(adapter), "restore_many", failing)
    response = await post_form(logged_in, _undo(AUTHOR, author.id, deleted.action_id, "restore"), {"_related": "1"})
    assert response.status_code == 400
    assert "The database rejected this restore: UNIQUE constraint failed: book.isbn" in _text(response)
    assert not await Author.filter(id=author.id).exists() and not await Book.exists()
    assert (await _latest(adapter)).action_id == deleted.action_id


# Insert order and stored values


def test_insert_order_puts_parents_first_and_is_deterministic():
    from devadmin.core.undo import Pending, insert_order

    plan = insert_order([Pending({"parent": 2}), Pending({"parent": 0}), Pending({}), Pending({"self": 3})])
    assert plan.order == [2, 0, 1, 3] and plan.deferred == {}
    cycle = insert_order([Pending({"a": 1}, frozenset({"a"})), Pending({"b": 0}, frozenset({"b"}))])
    assert cycle.order == [0, 1] and cycle.deferred == {0: ["a"]}
    assert insert_order([Pending({"a": 1}), Pending({"b": 0})]) is None
    chosen = insert_order([Pending({"a": 1}), Pending({"b": 0}, frozenset({"b"}))])
    assert chosen.order == [1, 0] and chosen.deferred == {1: ["b"]}


def test_insert_batches_group_rows_by_model_after_the_rows_they_need():
    from devadmin.core.undo import Pending, insert_order

    rows = [
        Pending({}, group="author"),
        Pending({"author": 0}, group="book"),
        Pending({"author": 0}, group="book"),
        Pending({"book": 1}, group="review"),
        Pending({"parent": 1, "author": 0}, group="book"),
        Pending({}, group="author"),
        Pending({"review": 3}, group="book"),
    ]
    plan = insert_order(rows)
    assert plan.batches == [[0, 5], [1, 2, 4], [3], [6]]
    assert sorted(index for batch in plan.batches for index in batch) == list(range(7))
    cycle = insert_order([Pending({"a": 1}, frozenset({"a"}), "x"), Pending({"b": 0}, frozenset({"b"}), "y")])
    assert cycle.batches == [[0], [1]]


@pytest.mark.parametrize("kind, stored, text", [
    ("decimal", "1E+1", "10"),
    ("decimal", "19.50", "19.50"),
    ("datetime", "2026-10-25T03:30:00+02:00", "2026-10-25T01:30:00+00:00"),
    ("datetime", "2026-10-25T03:30:00", "2026-10-25T03:30:00"),
    ("time", "10:30:00+05:00", "05:30:00"),
    ("enum", {"value": "draft", "label": "draft"}, "draft"),
    ("enum", {"value": 2, "label": "high"}, "2"),
    ("fk", {"pk": 7, "repr": "Leo"}, "7"),
    ("bool", True, "on"),
    ("bool", False, ""),
    ("json", {"a": [1]}, '{\n  "a": [\n    1\n  ]\n}'),
    ("int", 5, "5"),
    ("str", None, ""),
])
def test_stored_values_become_the_text_a_user_would_type(kind, stored, text):
    from devadmin.adapters.base import FieldInfo, FieldType
    from devadmin.core.forms import stored_text

    info = FieldInfo(
        name="f", label="F", type=FieldType(kind), nullable=False, pk=False, unique=False, editable=True,
        max_length=None, choices=None, has_default=False, relation=None, column="f",
    )
    assert stored_text(info, stored) == text


@pytest.mark.parametrize("kind, stored", [
    ("decimal", "abc"), ("datetime", "yesterday"), ("datetime", 5), ("fk", 7), ("bool", "yes"), ("int", 1.5),
    ("str", 5), ("unsupported", "x"), ("datetime", "0001-01-01T00:00:00+05:00"),
])
def test_unreadable_stored_values_are_refused(kind, stored):
    from devadmin.adapters.base import FieldInfo, FieldType
    from devadmin.core.forms import UNREADABLE, stored_text

    info = FieldInfo(
        name="f", label="F", type=FieldType(kind), nullable=False, pk=False, unique=False, editable=True,
        max_length=None, choices=None, has_default=False, relation=None, column="f",
    )
    with pytest.raises(ValueError, match=UNREADABLE):
        stored_text(info, stored)


class _NoChangeReviewAdmin(ModelAdmin):
    def has_change_permission(self, request, obj=None):
        return False


class _ScopedReviewAdmin(ModelAdmin):
    def get_queryset_filters(self, request):
        return [Filter("body", "eq", "nothing matches")]


class _HiddenReviewAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


@pytest.mark.parametrize("settings, reason", [
    ({"read_only_models": ["models.Review"]}, "Left cleared: You are not allowed to change it."),
    ({"overrides": {"models.Book": BookAdmin, "models.Review": _NoChangeReviewAdmin}}, "Left cleared: You are not allowed to change it."),
    ({"overrides": {"models.Book": BookAdmin, "models.Review": _ScopedReviewAdmin}}, "Left cleared: It is outside the rows you can change."),
    ({"overrides": {"models.Book": BookAdmin, "models.Review": _HiddenReviewAdmin}}, "Left cleared: You are not allowed to change it."),
])
async def test_references_that_cannot_be_put_back_never_block_the_rows(
    make_logged_in, author_with_books_and_reviews, adapter, settings, reason
):
    author = author_with_books_and_reviews
    books = sorted(await Book.filter(author_id=author.id).values_list("id", flat=True))
    reviews = sorted(await Review.all().values_list("id", flat=True))
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(**settings)
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    page = await client.get(path)
    text = _text(page)
    assert 'name="_related" value="1" checked' in page.text and "Yes, restore" in page.text
    assert "Also restore the 3 rows removed with it" in text and "put back" not in text.split("Yes, restore")[0].split("Also restore")[-1]
    assert "Cleared references that will not be put back" in text and text.count(reason) == 2
    assert "not possible" not in text and "cannot be restored" not in text
    hidden = "overrides" in settings and settings["overrides"]["models.Review"] is _HiddenReviewAdmin
    for review_id in reviews:
        line = f"models.Review #{review_id}: book ({reason})" if hidden else f"Reviews Review #{review_id}: Book ({reason})"
        assert line in text
    response = await post_form(client, path, {"_related": "1"})
    assert response.status_code == 303
    flash = unescape((await client.get(response.headers["location"])).text)
    assert 'Author "Reviewed" was restored, with 3 related rows. 2 references were left cleared.' in flash
    assert sorted(await Book.filter(author_id=author.id).values_list("id", flat=True)) == books
    assert await Review.filter(book_id__isnull=False).count() == 0
    created = await _latest(adapter)
    assert {change.model_key for change in created.changes} == {"models.Author", "models.Book"}


async def test_references_that_can_be_put_back_still_are_next_to_ones_that_cannot(
    make_logged_in, author_with_books_and_reviews, adapter
):
    author = author_with_books_and_reviews
    reviews = await Review.all().order_by("id")
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)

    class _OneReviewAdmin(ModelAdmin):
        def has_change_permission(self, request, obj=None):
            return obj is None or obj.id == reviews[0].id

    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Review": _OneReviewAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    text = _text(await client.get(path))
    assert "Also restore the 3 rows removed with it and put back the reference to them that was cleared" in text
    response = await post_form(client, path, {"_related": "1"})
    assert response.status_code == 303
    flash = unescape((await client.get(response.headers["location"])).text)
    assert "with 3 related rows and 1 reference put back. 1 reference was left cleared." in flash
    assert (await Review.get(id=reviews[0].id)).book_id == reviews[0].book_id
    assert (await Review.get(id=reviews[1].id)).book_id is None


# Fix round 1


class _GuardedAccountAdmin(ModelAdmin):
    readonly_fields = ["is_superuser"]


class _HiddenFlagAccountAdmin(ModelAdmin):
    exclude = ["is_superuser"]


async def test_a_deleted_superuser_comes_back_with_access_only_if_the_add_form_may_grant_it(make_logged_in, adapter):
    client = make_logged_in()
    account = await Account.create(email="boss@b.uz", password_hash="hash:x", is_superuser=True)
    await _delete(client, "/dev-admin/m/models.Account", account.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/models.Account", account.id, deleted.action_id, "restore")
    for admin_class in (_GuardedAccountAdmin, _HiddenFlagAccountAdmin):
        guarded = make_logged_in(overrides={"models.Account": admin_class})
        page = await guarded.get(path)
        assert "Stored as yes, restored as no: the add form does not let you grant access." in _text(page)
    response = await post_form(guarded, path, {"password_hash": "hash:chosen", "is_superuser": "on"})
    assert response.status_code == 303
    restored = await Account.get(id=account.id)
    assert (restored.is_superuser, restored.password_hash) == (False, None)


async def test_a_posted_value_for_a_sensitive_field_is_ignored(logged_in, adapter):
    account = await Account.create(email="gone@b.uz", password_hash="hash:x", api_token="t")
    await _delete(logged_in, "/dev-admin/m/models.Account", account.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/models.Account", account.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    assert 'name="password_hash"' not in page.text and 'name="api_token"' not in page.text
    response = await post_form(logged_in, path, {"password_hash": "hash:chosen", "api_token": "chosen"})
    assert response.status_code == 303
    restored = await Account.get(id=account.id)
    assert (restored.password_hash, restored.api_token) == (None, None)


async def test_values_the_add_form_does_not_set_are_restored_as_stored(make_logged_in, book, adapter):
    await _delete(make_logged_in(), BOOK, book.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": _ReadOnlyIsbnAdmin})
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    text = _text(await client.get(path))
    assert "Isbn 1 The add form does not let you set this; it is restored as stored." in text
    assert "Title Old The add form" not in text
    assert (await post_form(client, path, {})).status_code == 303
    assert (await Book.get(id=book.id)).isbn == "1"


async def _two_authors_deleted_together(client, adapter):
    authors = [await Author.create(name=name) for name in ("First", "Second")]
    books = {}
    for author in authors:
        books[author.id] = [
            (await Book.create(title=f"{author.name} {number}", isbn=f"{author.name}-{number}", price=1, status="draft", author=author)).id
            for number in range(2)
        ]
    data = {"action": "delete_selected", "selected": [str(author.id) for author in authors], "confirmed": "1"}
    assert (await post_form(client, "/dev-admin/m/models.Author/action", data)).status_code == 303
    return authors, books, await _latest(adapter)


async def test_a_bulk_delete_offers_this_objects_rows_and_the_other_objects_separately(logged_in, adapter):
    authors, books, deleted = await _two_authors_deleted_together(logged_in, adapter)
    first, second = authors
    path = _undo(AUTHOR, first.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    text = _text(page)
    assert "Also restore the 2 rows removed with it" in text and 'name="_related" value="1" checked' in page.text
    assert "Also restore the 3 other rows that action deleted independently of this one" in text
    assert 'name="_others" value="1">' in page.text
    assert "Removed with it Books (2) First 0 First 1" in text
    assert "Deleted by the same action, independently of it Authors (1) Second Books (2) Second 0 Second 1" in text
    assert (await post_form(logged_in, path, {"_related": "1"})).status_code == 303
    assert sorted(await Book.filter(author_id=first.id).values_list("id", flat=True)) == books[first.id]
    assert not await Author.filter(id=second.id).exists() and not await Book.filter(author_id=second.id).exists()
    second_path = _undo(AUTHOR, second.id, deleted.action_id, "restore")
    assert (await post_form(logged_in, second_path, {"_related": "1"})).status_code == 303
    assert sorted(await Book.filter(author_id=second.id).values_list("id", flat=True)) == books[second.id]


async def test_the_other_objects_of_a_bulk_delete_can_be_restored_too(logged_in, adapter):
    authors, books, deleted = await _two_authors_deleted_together(logged_in, adapter)
    path = _undo(AUTHOR, authors[0].id, deleted.action_id, "restore")
    assert (await post_form(logged_in, path, {"_related": "1", "_others": "1"})).status_code == 303
    assert await Author.filter(id__in=[author.id for author in authors]).count() == 2
    assert await Book.all().count() == 4


class _HiddenBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return False


@pytest.mark.parametrize("settings", [
    {"overrides": {"models.Book": _HiddenBookAdmin}},
    {"overrides": {}, "exclude_models": ["models.Book"]},
])
async def test_rows_of_models_the_viewer_cannot_see_are_redacted(make_logged_in, author_with_books_and_reviews, adapter, settings):
    author = author_with_books_and_reviews
    ids = sorted(await Book.filter(author_id=author.id).values_list("id", flat=True))
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(**settings)
    page = await client.get(_undo(AUTHOR, author.id, deleted.action_id, "restore"))
    text = _text(page)
    assert "Book 01" not in page.text and "Book 02" not in page.text
    assert f"models.Book (3) #{ids[0]} #{ids[1]} #{ids[2]}" in text
    assert ("You are not allowed to add models.Book." in text) or ("models.Book is not in the panel" in text)


@pytest.mark.parametrize("current, old", [
    (datetime(2026, 11, 1, 6, 30, tzinfo=UTC), datetime(2026, 11, 1, 5, 30, tzinfo=UTC)),
    (datetime(2026, 11, 1, 5, 30, tzinfo=UTC), datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
])
async def test_a_revert_in_the_repeated_hour_writes_the_stored_instant(make_kinds_logged_in, adapter, current, old):
    client = make_kinds_logged_in(timezone="America/New_York")
    gadget = await Gadget.create(code="g", happened_at=old)
    history = client.devadmin.history
    async with history.action(actor=None, summary="", kind="update", source="code") as act:
        before = history.snapshot(gadget)
        gadget.happened_at = current
        await gadget.save()
        await act.record_update(gadget, before=before)
    changed = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Gadget", gadget.id, changed.action_id, "revert")
    text = _text(await client.get(path))
    assert "Will be written." in text and "It already has this value." not in text
    assert (await post_form(client, path, {})).status_code == 303
    assert (await Gadget.get(id=gadget.id)).happened_at == old


async def _code_update(client, obj, **values):
    history = client.devadmin.history
    async with history.action(actor=None, summary="", kind="update", source="code") as act:
        before = history.snapshot(obj)
        for name, value in values.items():
            setattr(obj, name, value)
        await obj.save()
        await act.record_update(obj, before=before)


async def test_a_revert_writes_stored_text_exactly(logged_in, author, adapter):
    book = await Book.create(title="Spaced ", isbn="s", price=1, status="draft", author=author)
    await _code_update(logged_in, book, title="Plain")
    changed = await _latest(adapter)
    assert (await post_form(logged_in, _undo(BOOK, book.id, changed.action_id, "revert"), {})).status_code == 303
    assert (await Book.get(id=book.id)).title == "Spaced "
    await Author.filter(id=author.id).update(bio="")
    writer = await Author.get(id=author.id)
    await _code_update(logged_in, writer, bio="line\r\nbreak")
    changed = await _latest(adapter)
    assert (await post_form(logged_in, _undo(AUTHOR, author.id, changed.action_id, "revert"), {})).status_code == 303
    assert (await Author.get(id=author.id)).bio == ""
    await Author.filter(id=author.id).update(bio=" leading")
    await _code_update(logged_in, await Author.get(id=author.id), bio="other")
    changed = await _latest(adapter)
    await Author.filter(id=author.id).update(bio="leading")
    text = _text(await logged_in.get(_undo(AUTHOR, author.id, changed.action_id, "revert")))
    assert "It already has this value." not in text and "Will be written." in text


async def test_a_restore_writes_stored_text_exactly(logged_in, author, adapter):
    book = await Book.create(title=" Spaced\r\n", isbn="s ", price=1, status="draft", author=author)
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    assert (await post_form(logged_in, _undo(BOOK, book.id, deleted.action_id, "restore"), {})).status_code == 303
    restored = await Book.get(id=book.id)
    assert (restored.title, restored.isbn) == (" Spaced\r\n", "s ")


async def test_a_cleared_reference_that_was_not_stored_is_listed(make_logged_in, author_with_books_and_reviews, adapter):
    client = make_logged_in(sensitive_patterns=("password", "hash", "token", "book"), overrides={})
    author = author_with_books_and_reviews
    await _delete(client, AUTHOR, author.id)
    deleted = await _latest(adapter)
    text = _text(await client.get(_undo(AUTHOR, author.id, deleted.action_id, "restore")))
    assert "Cleared references that will not be put back" in text
    assert text.count("Not stored, so it cannot be put back.") == 2


class _ReadOnlyBookReviewAdmin(ModelAdmin):
    readonly_fields = ["book"]


async def test_a_reference_put_back_on_a_read_only_field_says_so(make_logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Review": _ReadOnlyBookReviewAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    text = _text(await client.get(path))
    assert text.count("Will be put back, although the form of that model does not let you edit this field.") == 2
    assert (await post_form(client, path, {"_related": "1"})).status_code == 303
    assert await Review.filter(book_id__isnull=False).count() == 2


async def test_a_reference_set_by_someone_else_during_the_restore_is_left_alone(
    logged_in, author_with_books_and_reviews, author, adapter, monkeypatch
):
    writer = author_with_books_and_reviews
    review = await Review.all().order_by("id").first()
    await _delete(logged_in, AUTHOR, writer.id)
    deleted = await _latest(adapter)
    elsewhere = await Book.create(title="Elsewhere", isbn="else", price=1, status="draft", author=author)
    original = type(adapter).set_many_if

    async def racing(self, model, field, expected, values):
        if review.id in [pk for pk, _ in values]:
            await Review.filter(id=review.id).update(book_id=elsewhere.id)
        return await original(self, model, field, expected, values)

    monkeypatch.setattr(type(adapter), "set_many_if", racing)
    response = await post_form(logged_in, _undo(AUTHOR, writer.id, deleted.action_id, "restore"), {"_related": "1"})
    assert response.status_code == 303
    flash = await logged_in.get(response.headers["location"])
    assert "1 reference had been set again or removed meanwhile and was left as it is." in unescape(flash.text)
    assert (await Review.get(id=review.id)).book_id == elsewhere.id
    created = await _latest(adapter)
    assert str(review.id) not in [change.object_pk for change in created.changes if change.model_key == "models.Review"]


async def test_an_entry_without_a_link_answers_404(logged_in, book, adapter):
    record = ChangeRecord(
        model_key="models.Book", object_pk=str(book.id), object_repr="Old", op="update",
        changes={"title": {"old": "Older", "new": "Old"}}, snapshot={}, field_labels={},
    )
    action_id = await _insert(adapter, [record, record])
    history = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert f"/{action_id}/revert" not in history.text
    assert (await logged_in.get(_undo(BOOK, book.id, action_id, "revert"))).status_code == 404


async def test_the_reference_put_back_by_a_restore_can_be_reverted(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    await post_form(logged_in, _undo(AUTHOR, author.id, deleted.action_id, "restore"), {"_related": "1"})
    restored = await _latest(adapter)
    review = await Review.filter(book_id__isnull=False).order_by("id").first()
    history = await logged_in.get(f"/dev-admin/m/models.Review/{review.id}/history")
    path = _undo("/dev-admin/m/models.Review", review.id, restored.action_id, "revert")
    assert f'href="{path}"' in history.text
    assert (await post_form(logged_in, path, {})).status_code == 303
    assert (await Review.get(id=review.id)).book_id is None


async def test_checking_a_large_cascade_runs_a_bounded_number_of_queries(logged_in, author_with_30_books, adapter, count_queries):
    from tests.app.models import Tag

    first, second = await Tag.create(name="first"), await Tag.create(name="second")
    for book in await Book.filter(author_id=author_with_30_books.id):
        await Review.create(body="r", rating=1, book=book)
        await book.tags.add(first, second)
    await _delete(logged_in, AUTHOR, author_with_30_books.id)
    deleted = await _latest(adapter)
    with count_queries() as counter:
        page = await logged_in.get(_undo(AUTHOR, author_with_30_books.id, deleted.action_id, "restore"))
    text = _text(page)
    assert page.status_code == 200
    assert "Also restore the 30 rows removed with it and put back the 30 references to them that were cleared" in text
    assert "60 links of the rows to restore will be put back." in text
    assert counter.count < 15, counter.count


LIMITED_ROLE = "devadmin_test_limited"


@asynccontextmanager
async def _limited_role(adapter, monkeypatch):
    connection = connections.get("default")
    await connection.execute_script(
        f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{LIMITED_ROLE}')"
        f" THEN CREATE ROLE {LIMITED_ROLE}; END IF; END $$;"
        f" GRANT USAGE ON SCHEMA public TO {LIMITED_ROLE};"
        f" GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {LIMITED_ROLE};"
        f" GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {LIMITED_ROLE};"
    )

    @asynccontextmanager
    async def limited(self):
        async with in_transaction() as transaction:
            await transaction.execute_script(f"SET LOCAL ROLE {LIMITED_ROLE}")
            yield transaction

    monkeypatch.setattr(type(adapter), "atomic", limited)
    try:
        yield
    finally:
        monkeypatch.undo()
        await connection.execute_script(f"DROP OWNED BY {LIMITED_ROLE}; DROP ROLE {LIMITED_ROLE};")


@pytest.mark.postgres
async def test_postgres_a_role_without_sequence_rights_gets_a_clean_refusal(logged_in, author, adapter, monkeypatch):
    book = await Book.create(title="Ahead", isbn="pg-ahead", price=1, status="draft", author=author)
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    connection = connections.get("default")
    await connection.execute_script("SELECT setval(pg_get_serial_sequence('\"book\"', 'id'), 1, false)")
    async with _limited_role(adapter, monkeypatch):
        response = await post_form(logged_in, _undo(BOOK, book.id, deleted.action_id, "restore"), {})
    assert response.status_code == 400
    text = _text(response)
    assert "Nothing was restored:" in text and "likely for lack of the SELECT or UPDATE privilege on it (permission denied" in text
    assert not await Book.filter(id=book.id).exists()
    assert (await _latest(adapter)).action_id == deleted.action_id


@pytest.mark.postgres
async def test_postgres_a_role_with_only_sequence_usage_restores_a_key_below_the_sequence(
    logged_in, author, adapter, monkeypatch
):
    books = [await Book.create(title=f"B{n}", isbn=f"pg{n}", price=1, status="draft", author=author) for n in range(2)]
    await _delete(logged_in, BOOK, books[0].id)
    deleted = await _latest(adapter)
    async with _limited_role(adapter, monkeypatch):
        response = await post_form(logged_in, _undo(BOOK, books[0].id, deleted.action_id, "restore"), {})
    assert response.status_code == 303, response.text
    assert await Book.filter(id=books[0].id).exists()


async def test_a_cascaded_leaf_points_at_its_parent_and_never_checks_the_other_rows(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    root = await Node.create(name="root")
    leaf = await Node.create(name="leaf", parent=root)
    await _delete(client, "/dev-admin/m/kinds.Node", root.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Node", leaf.id, deleted.action_id, "restore")
    page = await client.get(path)
    assert "_related" not in page.text and "checked" not in page.text and "Yes, restore" not in page.text
    assert f'<a href="{_undo("/dev-admin/m/kinds.Node", root.id, deleted.action_id, "restore")}">Restore node root first</a>' in page.text
    assert (await post_form(client, path, {"_others": "1"})).status_code == 303
    assert {node.id: node.parent_id for node in await Node.all()} == {root.id: None, leaf.id: root.id}


# Fix round 2


async def test_a_book_of_a_bulk_deleted_author_never_brings_back_the_authors_by_default(logged_in, adapter):
    authors, books, deleted = await _two_authors_deleted_together(logged_in, adapter)
    first, second = authors
    book_id = books[first.id][0]
    path = _undo(BOOK, book_id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    text = _text(page)
    assert "This object cannot be restored:" in text
    assert f"Author: The row it refers to (#{first.id}) does not exist. It was deleted by the same action: restore author First first." in text
    assert f'<a href="{_undo(AUTHOR, first.id, deleted.action_id, "restore")}">Restore author First first</a>' in page.text
    assert "checked" not in page.text and "Yes, restore" not in page.text
    assert not await Author.exists()


async def test_objects_selected_together_are_never_removed_with_each_other(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    parent = await Node.create(name="parent")
    child = await Node.create(name="child", parent=parent)
    data = {"action": "delete_selected", "selected": [str(parent.id), str(child.id)], "confirmed": "1"}
    assert (await post_form(client, "/dev-admin/m/kinds.Node/action", data)).status_code == 303
    deleted = await _latest(adapter)
    assert deleted.meta["selected"] == {"model": "kinds.Node", "pks": [str(parent.id), str(child.id)]}
    page = await client.get(_undo("/dev-admin/m/kinds.Node", parent.id, deleted.action_id, "restore"))
    text = _text(page)
    assert "_related" not in page.text and 'name="_others" value="1">' in page.text
    assert "Deleted by the same action, independently of it Nodes (1) child" in text
    assert (await post_form(client, _undo("/dev-admin/m/kinds.Node", parent.id, deleted.action_id, "restore"), {})).status_code == 303
    assert {node.id for node in await Node.all()} == {parent.id}


def test_stored_times_keep_their_microseconds():
    from datetime import time

    from devadmin.adapters.base import FieldInfo, FieldType
    from devadmin.core.forms import same_value, stored_value

    info = FieldInfo(
        name="t", label="T", type=FieldType.TIME, nullable=True, pk=False, unique=False, editable=True,
        max_length=None, choices=None, has_default=False, relation=None, column="t",
    )
    assert stored_value(info, "12:00:00.123456") == time(12, 0, 0, 123456, tzinfo=UTC)
    assert stored_value(info, "17:00:00.123456+05:00") == time(12, 0, 0, 123456, tzinfo=UTC)
    assert not same_value(info, time(12, 0, 0, 123000), time(12, 0, 0, 123999))
    assert same_value(info, time(12, 0, 0, 5), time(12, 0, 0, 5, tzinfo=UTC))


@pytest.mark.postgres
async def test_postgres_a_time_is_reverted_and_restored_to_the_microsecond(make_kinds_logged_in, adapter):
    from datetime import time

    client = make_kinds_logged_in()
    exact = time(12, 0, 0, 123456, tzinfo=UTC)
    gadget = await Gadget.create(code="t", at_time=exact)
    stored = (await Gadget.get(id=gadget.id)).at_time
    await _code_update(client, gadget, at_time=time(12, 0, 0, 123999, tzinfo=UTC))
    changed = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Gadget", gadget.id, changed.action_id, "revert")
    assert "Will be written." in _text(await client.get(path))
    assert (await post_form(client, path, {})).status_code == 303
    assert (await Gadget.get(id=gadget.id)).at_time == stored
    await _delete(client, "/dev-admin/m/kinds.Gadget", gadget.id)
    deleted = await _latest(adapter)
    assert (await post_form(client, _undo("/dev-admin/m/kinds.Gadget", gadget.id, deleted.action_id, "restore"), {})).status_code == 303
    assert (await Gadget.get(id=gadget.id)).at_time == stored


async def test_problems_of_hidden_rows_show_no_labels_or_values(make_logged_in, author, adapter):
    action_id = await _insert(adapter, [
        ChangeRecord(
            model_key="models.Author", object_pk="50", object_repr="Visible", op="delete", changes={},
            snapshot={"id": 50, "name": "Visible", "bio": None}, field_labels={},
        ),
        ChangeRecord(
            model_key="models.Book", object_pk="60", object_repr="Secret title", op="delete", changes={},
            snapshot={"id": 60, "title": "Secret title", "isbn": "s", "price": "1.00",
                      "status": {"value": "draft", "label": "draft"}, "author": {"pk": 50, "repr": "Visible"},
                      "publisher": {"pk": 999, "repr": "Gone house"}},
            field_labels={"publisher": {"label": "Publishing house", "type": "fk"}},
        ),
    ], kind="delete")
    client = make_logged_in(overrides={"models.Book": _HiddenBookAdmin})
    text = _text(await client.get(_undo(AUTHOR, 50, action_id, "restore")))
    assert "models.Book #60: publisher: The row it refers to does not exist." in text
    assert "999" not in text and "Publishing house" not in text and "Secret title" not in text and "Gone house" not in text


async def test_only_skipped_references_are_still_listed(logged_in, author, adapter):
    book = await Book.create(title="Lonely", isbn="lonely", price=1, status="draft", author=author)
    review = await Review.create(body="r", rating=1, book=book)
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    other = await Book.create(title="Other", isbn="other", price=1, status="draft", author=author)
    await Review.filter(id=review.id).update(book_id=other.id)
    page = await logged_in.get(_undo(BOOK, book.id, deleted.action_id, "restore"))
    text = _text(page)
    assert f"Reviews Review #{review.id}: Book (Skipped: it has been set again since.)" in text
    assert "No other rows were changed by that action." not in text and "_related" not in page.text
    assert "Yes, restore" in page.text


async def _account_deleted_with_an_author(adapter) -> tuple[int, int]:
    action_id = await _insert(adapter, [
        ChangeRecord(
            model_key="models.Author", object_pk="70", object_repr="Owner", op="delete", changes={},
            snapshot={"id": 70, "name": "Owner", "bio": None}, field_labels={},
        ),
        ChangeRecord(
            model_key="models.Account", object_pk="71", object_repr="boss@b.uz", op="delete", changes={},
            snapshot={"id": 71, "email": "boss@b.uz", "password_hash": {"sensitive": True}, "is_superuser": True,
                      "is_active": True, "api_token": {"sensitive": True}},
            field_labels={"password_hash": {"label": "Password hash", "type": "str", "sensitive": True},
                          "api_token": {"label": "Api token", "type": "str", "sensitive": True}},
        ),
    ], kind="delete")
    return action_id, 71


@pytest.mark.parametrize("admin_class, granted", [(None, True), (_GuardedAccountAdmin, False), (_HiddenFlagAccountAdmin, False)])
async def test_a_related_user_row_gets_the_access_flag_by_the_same_rule(make_logged_in, adapter, admin_class, granted):
    action_id, account_id = await _account_deleted_with_an_author(adapter)
    overrides = {"models.Book": BookAdmin} if admin_class is None else {"models.Account": admin_class}
    client = make_logged_in(overrides=overrides)
    path = _undo(AUTHOR, 70, action_id, "restore")
    response = await post_form(client, path, {"_others": "1", "is_superuser": "on", "password_hash": "hash:pw"})
    assert response.status_code == 303, response.text
    restored = await Account.get(id=account_id)
    assert (restored.is_superuser, restored.password_hash) == (granted, None)


async def test_a_post_against_a_read_only_access_flag_restores_it_off(make_logged_in, adapter):
    account = await Account.create(email="boss@b.uz", password_hash="hash:x", is_superuser=True)
    await _delete(make_logged_in(), "/dev-admin/m/models.Account", account.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Account": _GuardedAccountAdmin})
    response = await post_form(client, _undo("/dev-admin/m/models.Account", account.id, deleted.action_id, "restore"), {"is_superuser": "on"})
    assert response.status_code == 303
    assert (await Account.get(id=account.id)).is_superuser is False
    snapshot = (await _latest(adapter)).changes[0].snapshot
    assert snapshot["is_superuser"] is False


# Fix round 3

NODE = "/dev-admin/m/kinds.Node"


async def _nodes_in_a_circle(client, adapter, names):
    nodes = [await Node.create(name=name) for name in names]
    for index, node in enumerate(nodes):
        node.parent_id = nodes[(index + 1) % len(nodes)].id
        await node.save()
    data = {"action": "delete_selected", "selected": [str(node.id) for node in nodes], "confirmed": "1"}
    assert (await post_form(client, "/dev-admin/m/kinds.Node/action", data)).status_code == 303
    return nodes, await _latest(adapter)


@pytest.mark.parametrize("names", [("a", "b"), ("a", "b", "c")])
async def test_selected_rows_in_a_circle_offer_an_explicit_together_button(make_kinds_logged_in, adapter, names):
    client = make_kinds_logged_in()
    nodes, deleted = await _nodes_in_a_circle(client, adapter, names)
    path = _undo(NODE, nodes[0].id, deleted.action_id, "restore")
    page = await client.get(path)
    text = _text(page)
    others = len(nodes) - 1
    label = "the other row of that action" if others == 1 else f"the {others} other rows of that action"
    assert f'<button type="submit" class="button primary" name="_others" value="1">Restore it together with {label}</button>' in page.text
    assert "first</a>" not in page.text and "Yes, restore" not in page.text and "checked" not in page.text
    assert "Deleted by the same action, independently of it Nodes" in text
    assert (await post_form(client, path, {"_others": "1"})).status_code == 303
    assert {node.id: node.parent_id for node in await Node.all()} == {
        node.id: nodes[(index + 1) % len(nodes)].id for index, node in enumerate(nodes)
    }


async def test_no_first_guidance_when_the_default_restore_works(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    first = await Node.create(name="x")
    second = await Node.create(name="y", parent=first)
    first.parent_id = second.id
    await first.save()
    await _delete(client, NODE, first.id)
    deleted = await _latest(adapter)
    page = await client.get(_undo(NODE, first.id, deleted.action_id, "restore"))
    text = _text(page)
    assert "Yes, restore" in page.text and 'name="_related" value="1" checked' in page.text
    assert "first</a>" not in page.text and "Restore node y first" not in text


async def test_a_failed_post_keeps_the_choice_that_was_submitted(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    first = await Node.create(name="x")
    second = await Node.create(name="y", parent=first)
    first.parent_id = second.id
    await first.save()
    await _delete(client, NODE, first.id)
    deleted = await _latest(adapter)
    path = _undo(NODE, first.id, deleted.action_id, "restore")
    response = await post_form(client, path, {})
    assert response.status_code == 400 and "Nothing was restored:" in response.text
    assert 'name="_related" value="1">' in response.text and 'name="_related" value="1" checked' not in response.text
    assert not await Node.exists()


@pytest.mark.parametrize("selected", [
    {"model": ["kinds.Node"], "pks": ["1"]},
    {"model": {"a": 1}, "pks": ["1"]},
    {"model": "kinds.Node", "pks": [1, {"a": 1}]},
    {"model": "kinds.Node", "pks": "1"},
    "kinds.Node",
    ["kinds.Node", "1"],
    None,
])
async def test_a_malformed_selection_record_is_ignored(make_kinds_logged_in, adapter, selected):
    client = make_kinds_logged_in()
    action_id = await _insert(adapter, [
        ChangeRecord(
            model_key="kinds.Node", object_pk="1", object_repr="root", op="delete", changes={},
            snapshot={"id": 1, "name": "root", "parent": None, "guard": None, "hold": None}, field_labels={},
        ),
        ChangeRecord(
            model_key="kinds.Node", object_pk="2", object_repr="child", op="delete", changes={},
            snapshot={"id": 2, "name": "child", "parent": {"pk": 1, "repr": "root"}, "guard": None, "hold": None},
            field_labels={},
        ),
    ], kind="delete", meta={"selected": selected})
    page = await client.get(_undo(NODE, 1, action_id, "restore"))
    assert page.status_code == 200
    assert "Removed with it Nodes (1) child" in _text(page)


async def test_changes_a_restore_does_not_touch_are_counted(logged_in, book, other_book, adapter):
    action_id = await _insert(adapter, [
        ChangeRecord(
            model_key="models.Book", object_pk=str(book.id), object_repr="Old", op="delete", changes={},
            snapshot={"id": book.id, "title": "Old"}, field_labels={},
        ),
        ChangeRecord(
            model_key="models.Book", object_pk=str(other_book.id), object_repr="Other", op="update",
            changes={"title": {"old": "Before", "new": "Other"}}, snapshot={}, field_labels={},
        ),
        ChangeRecord(
            model_key="models.Author", object_pk=str(book.author_id), object_repr="Leo", op="update",
            changes={"bio": {"old": None, "new": "x"}}, snapshot={}, field_labels={},
        ),
    ], kind="delete")
    await Book.filter(id=book.id).delete()
    text = _text(await logged_in.get(_undo(BOOK, book.id, action_id, "restore")))
    assert "That action also made 2 other changes, which a restore does not touch." in text
    assert "No other rows were changed by that action." not in text


async def test_the_sequence_refusal_names_the_privilege_only_when_it_is_the_cause(monkeypatch):
    from tortoise.exceptions import OperationalError

    from devadmin.adapters.base import RejectedValue
    from devadmin.adapters.tortoise import queries

    class Refusal(Exception):
        def __init__(self, text, sqlstate):
            super().__init__(text)
            self.sqlstate = sqlstate

    class Connection:
        capabilities = type("Capabilities", (), {"dialect": "postgres"})()

        def __init__(self, error):
            self.error = error

        async def execute_query_dict(self, sql):
            return [{"name": "public.thing_id_seq", "last": None}]

        async def execute_query(self, sql):
            raise OperationalError(self.error)

    def model(error):
        field = type("Field", (), {"generated": True})()
        meta = type("Meta", (), {
            "db": Connection(error), "pk": field, "db_table": "thing", "schema": None,
            "fields_db_projection": {"id": "id"}, "pk_attr": "id",
        })()
        return type("Thing", (), {"_meta": meta})

    with pytest.raises(RejectedValue) as denied:
        await queries._advance_key_sequence(model(Refusal("permission denied for sequence thing_id_seq", "42501")), 5)
    assert "likely for lack of the SELECT or UPDATE privilege" in str(denied.value)
    with pytest.raises(RejectedValue) as other:
        await queries._advance_key_sequence(model(Refusal("the server went away", "08006")), 5)
    assert "privilege" not in str(other.value) and "(the server went away)" in str(other.value)


# Many-to-many links


from tests.app.models import Tag  # noqa: E402


async def _set_tags(client, book, tags):
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", *[str(t.id) for t in tags]]})
    assert response.status_code == 303, response.text


async def _tag_names(book) -> list[str]:
    return sorted(tag.name for tag in await (await Book.get(id=book.id)).tags.all())


class _ScopedTags(ModelAdmin):
    def get_queryset_filters(self, request):
        return [Filter("name", "istartswith", "v")]


class _ReadOnlyTagsBookAdmin(BookAdmin):
    readonly_fields = ["tags"]


async def test_reverting_a_link_change_puts_the_old_set_back(logged_in, book, adapter):
    classic, russian, drama = [await Tag.create(name=name) for name in ("classic", "russian", "drama")]
    await book.tags.add(classic, russian)
    await _set_tags(logged_in, book, [russian, drama])
    changed = await _latest(adapter)
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    page = await logged_in.get(path)
    text = _text(page)
    assert f"Tags russian (#{russian.id}), drama (#{drama.id}) classic (#{classic.id}), russian (#{russian.id}) Will be written." in text
    response = await post_form(logged_in, path, {})
    assert response.status_code == 303 and await _tag_names(book) == ["classic", "russian"]
    reverted = await _latest(adapter)
    assert reverted.meta["revert"]["action"] == changed.action_id
    assert [item["repr"] for item in reverted.changes[0].changes["tags"]["new"]] == ["classic", "russian"]
    again = await logged_in.get(path)
    assert "It already has this value." in _text(again) and "Yes, revert" not in _text(again)


async def test_a_vanished_target_is_skipped_and_listed_without_blocking_the_revert(logged_in, book, adapter):
    classic, russian = await Tag.create(name="classic"), await Tag.create(name="russian")
    await book.tags.add(classic, russian)
    await _set_tags(logged_in, book, [])
    changed = await _latest(adapter)
    gone = classic.id
    await classic.delete()
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    text = _text(await logged_in.get(path))
    assert f"Will be written. Skipped, because the row no longer exists or you cannot choose it: #{gone}." in text
    response = await post_form(logged_in, path, {})
    assert response.status_code == 303 and await _tag_names(book) == ["russian"]


async def test_a_link_revert_keeps_hidden_links_and_skips_rows_outside_the_scope(make_logged_in, book, adapter):
    visible, secret, other = [await Tag.create(name=name) for name in ("visible", "secret", "vintage")]
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    await book.tags.add(visible, secret)
    await _set_tags(writer, book, [other])
    changed = await _latest(adapter)
    await book.tags.add(secret)
    scoped = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": _ScopedTags})
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    text = _text(await scoped.get(path))
    assert "secret" not in text and f"#{secret.id}" in text
    response = await post_form(scoped, path, {})
    assert response.status_code == 303 and await _tag_names(book) == ["secret", "visible"]


async def test_a_link_field_the_form_does_not_write_is_not_reverted(make_logged_in, book, adapter):
    (classic,) = [await Tag.create(name="classic")]
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    await _set_tags(writer, book, [classic])
    changed = await _latest(adapter)
    locked = make_logged_in(overrides={"models.Book": _ReadOnlyTagsBookAdmin})
    text = _text(await locked.get(_undo(BOOK, book.id, changed.action_id, "revert")))
    assert "Read-only here: the change form does not write it." in text and "Yes, revert" not in text


async def test_a_restored_object_gets_its_links_back(logged_in, book, adapter):
    classic, russian = await Tag.create(name="classic"), await Tag.create(name="russian")
    await book.tags.add(classic, russian)
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    text = _text(await logged_in.get(path))
    assert f"Tags classic (#{classic.id}), russian (#{russian.id}) Links are put back" in text
    assert "2 links of the rows to restore will be put back." in text
    response = await post_form(logged_in, path, {})
    assert response.status_code == 303 and await _tag_names(book) == ["classic", "russian"]
    created = await _latest(adapter)
    assert [item["repr"] for item in created.changes[0].changes["tags"]["new"]] == ["classic", "russian"]


async def test_a_missing_or_unchoosable_end_is_skipped_and_listed(make_logged_in, book, adapter):
    visible, secret, gone = [await Tag.create(name=name) for name in ("visible", "secret", "vanished")]
    await book.tags.add(visible, secret, gone)
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    await _delete(writer, BOOK, book.id)
    deleted = await _latest(adapter)
    gone_id = gone.id
    await gone.delete()
    scoped = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": _ScopedTags})
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    text = _text(await scoped.get(path))
    assert "Links that will not be put back" in text
    assert f"#{secret.id}, #{gone_id} (Left out: that row no longer exists or you cannot choose it.)" in text
    assert "secret" not in text
    response = await post_form(scoped, path, {})
    assert response.status_code == 303 and await _tag_names(book) == ["visible"]


async def test_links_are_not_put_back_where_the_form_does_not_let_the_viewer_edit_them(make_logged_in, book, adapter):
    (classic,) = [await Tag.create(name="classic")]
    await book.tags.add(classic)
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    await _delete(writer, BOOK, book.id)
    deleted = await _latest(adapter)
    locked = make_logged_in(overrides={"models.Book": _ReadOnlyTagsBookAdmin})
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    assert "Left out: the form does not let you edit this field." in _text(await locked.get(path))
    response = await post_form(locked, path, {})
    assert response.status_code == 303 and await _tag_names(book) == []


async def test_rows_restored_with_an_object_get_their_links_back(logged_in, books, adapter):
    author = await books[0].author
    await _delete(logged_in, AUTHOR, author.id)
    deleted = await _latest(adapter)
    response = await post_form(logged_in, _undo(AUTHOR, author.id, deleted.action_id, "restore"), {"_related": "1"})
    assert response.status_code == 303
    assert await _tag_names(books[0]) == ["classic", "russian"]
    created = await _latest(adapter)
    war = next(c for c in created.changes if (c.model_key, c.object_pk) == ("models.Book", str(books[0].id)))
    assert [item["repr"] for item in war.changes["tags"]["new"]] == ["classic", "russian"]


async def test_restoring_a_deleted_tag_puts_back_the_links_to_it_and_records_them_on_the_owner(logged_in, books, adapter):
    classic = await Tag.get(name="classic")
    await _delete(logged_in, "/dev-admin/m/models.Tag", classic.id)
    deleted = await _latest(adapter)
    assert await _tag_names(books[0]) == ["russian"]
    path = _undo("/dev-admin/m/models.Tag", classic.id, deleted.action_id, "restore")
    response = await post_form(logged_in, path, {})
    assert response.status_code == 303
    assert await _tag_names(books[0]) == ["classic", "russian"] and await _tag_names(books[2]) == ["classic"]
    created = await _latest(adapter)
    updates = {change.object_pk: change for change in created.changes if change.op == "update"}
    assert set(updates) == {str(books[0].id), str(books[2].id)}
    assert updates[str(books[2].id)].changes["tags"] == {"old": [], "new": [{"pk": classic.id, "repr": "classic"}]}


class _ReadOnlyBookAdmin(BookAdmin):
    def has_change_permission(self, request, obj=None):
        return False


async def test_links_to_a_restored_tag_need_change_permission_on_the_owner(make_logged_in, books, adapter):
    classic = await Tag.get(name="classic")
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    await _delete(writer, "/dev-admin/m/models.Tag", classic.id)
    deleted = await _latest(adapter)
    limited = make_logged_in(overrides={"models.Book": _ReadOnlyBookAdmin})
    path = _undo("/dev-admin/m/models.Tag", classic.id, deleted.action_id, "restore")
    text = _text(await limited.get(path))
    assert f"#{books[0].id}, #{books[2].id} (Left out: that row no longer exists or you may not change it.)" in text
    response = await post_form(limited, path, {})
    assert response.status_code == 303 and await _tag_names(books[0]) == ["russian"]


async def test_an_entry_without_link_data_says_links_were_not_recorded(logged_in, book, adapter):
    snapshot = {"id": book.id, "title": "Old", "isbn": "1", "price": "1", "status": {"value": "draft", "label": "draft"},
                "published_on": None, "meta": None, "author": {"pk": book.author_id, "repr": "Leo Tolstoy"}, "publisher": None}
    change = ChangeRecord("models.Book", str(book.id), "Old", "delete", {}, snapshot, {})
    action_id = await _insert(adapter, [change], kind="delete")
    await Book.filter(id=book.id).delete()
    text = _text(await logged_in.get(_undo(BOOK, book.id, action_id, "restore")))
    assert "Tags - Links were not recorded for this entry, so they are not restored." in text
    response = await post_form(logged_in, _undo(BOOK, book.id, action_id, "restore"), {})
    assert response.status_code == 303 and await _tag_names(book) == []


async def test_a_restored_peer_gets_links_back_on_both_sides(make_kinds_logged_in, adapter):
    from tests.app.kinds import Peer

    client = make_kinds_logged_in()
    ann, bob = await Peer.create(name="ann"), await Peer.create(name="bob")
    await ann.friends.add(bob, ann)
    await bob.friends.add(ann)
    await _delete(client, "/dev-admin/m/kinds.Peer", ann.id)
    deleted = await _latest(adapter)
    response = await post_form(client, _undo("/dev-admin/m/kinds.Peer", ann.id, deleted.action_id, "restore"), {})
    assert response.status_code == 303
    assert sorted(peer.name for peer in await ann.friends.all()) == ["ann", "bob"]
    assert [peer.name for peer in await bob.friends.all()] == ["ann"]


async def test_a_revert_that_keeps_hidden_links_says_so(make_logged_in, book, adapter):
    visible, secret = await Tag.create(name="visible"), await Tag.create(name="secret")
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    await _set_tags(writer, book, [visible, secret])
    changed = await _latest(adapter)
    scoped = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": _ScopedTags})
    path = _undo(BOOK, book.id, changed.action_id, "revert")
    text = _text(await scoped.get(path))
    assert "Will be written. 1 linked row you cannot see is kept." in text
    assert (await post_form(scoped, path, {})).status_code == 303
    assert await _tag_names(book) == ["secret"]


async def test_a_restore_never_pushes_an_owner_past_the_link_bound(logged_in, book, adapter, monkeypatch):
    import devadmin.web.views_undo

    kept, first, second = [await Tag.create(name=name) for name in ("kept", "first", "second")]
    await book.tags.add(kept, first, second)
    response = await post_form(
        logged_in,
        "/dev-admin/m/models.Tag/action",
        {"action": "delete_selected", "selected": [str(first.id), str(second.id)], "confirmed": "1"},
    )
    assert response.status_code == 303
    deleted = await _latest(adapter)
    monkeypatch.setattr(devadmin.web.views_undo, "MAX_LINKS", 2)
    path = _undo("/dev-admin/m/models.Tag", first.id, deleted.action_id, "restore")
    response = await post_form(logged_in, path, {"_others": "1"})
    assert response.status_code == 303
    assert await Tag.filter(id__in=[first.id, second.id]).count() == 2
    assert await _tag_names(book) == ["first", "kept"]
    assert "1 link was put back. 1 link was left out." in _text(await logged_in.get(response.headers["location"]))


async def test_links_to_many_restored_targets_are_checked_in_one_batch(logged_in, author, adapter, monkeypatch):
    import devadmin.web.views_undo

    books = [
        await Book.create(title=f"B{number}", isbn=f"batch-{number}", price=1, status="draft", author=author)
        for number in range(3)
    ]
    tags = [await Tag.create(name=f"t{number}") for number in range(20)]
    for book in books:
        await book.tags.add(*tags)
    response = await post_form(
        logged_in,
        "/dev-admin/m/models.Tag/action",
        {"action": "delete_selected", "selected": [str(tag.id) for tag in tags], "confirmed": "1"},
    )
    assert response.status_code == 303
    deleted = await _latest(adapter)
    calls = {"count_links": 0, "scoped_rows": 0}
    count_links, scoped_rows = adapter.count_links, devadmin.web.views_undo.scoped_rows

    async def counted_links(*args, **kwargs):
        calls["count_links"] += 1
        return await count_links(*args, **kwargs)

    async def counted_rows(*args, **kwargs):
        calls["scoped_rows"] += 1
        return await scoped_rows(*args, **kwargs)

    monkeypatch.setattr(logged_in.devadmin.config.adapter, "count_links", counted_links)
    monkeypatch.setattr(devadmin.web.views_undo, "scoped_rows", counted_rows)
    path = _undo("/dev-admin/m/models.Tag", tags[0].id, deleted.action_id, "restore")
    response = await post_form(logged_in, path, {"_others": "1"})
    assert response.status_code == 303
    assert calls == {"count_links": 1, "scoped_rows": 1}
    assert [len(await book.tags.all()) for book in books] == [20, 20, 20]


async def _restore_scenario(client, adapter, size, prefix="a"):
    import hashlib
    import json
    from datetime import date

    from tests.app.models import Publisher, Tag

    writer = await Author.create(name="Prolific")
    house = await Publisher.create(name="House")
    tags = [await Tag.create(name=f"{prefix} tag {number}") for number in range(3)]
    for number in range(size):
        book = await Book.create(
            title=f"Book {number}", isbn=f"{prefix}-{number}", price=Decimal("12.35"), status=Status.published,
            published_on=date(2001, 2, 3) if number % 2 else None, meta={"n": number, "lang": "en"} if number % 3 else None,
            author=writer, publisher=house if number % 2 else None,
        )
        await book.tags.add(*tags[: number % 3 + 1])
        if number % 2 == 0:
            await Review.create(body=f"Review {number}", rating=4, book=book)
    await _delete(client, AUTHOR, writer.id)
    deleted = await _latest(adapter)
    path = _undo(AUTHOR, writer.id, deleted.action_id, "restore")
    return path, lambda entry: hashlib.sha256(json.dumps(
        [(c.model_key, c.object_pk, c.object_repr, c.op, c.changes, c.snapshot, c.field_labels) for c in entry.changes],
        sort_keys=True, default=str,
    ).encode()).hexdigest()


async def test_a_large_restore_costs_queries_by_model_not_by_row(logged_in, adapter, count_queries):
    path, _ = await _restore_scenario(logged_in, adapter, 4)
    with count_queries() as small:
        assert (await post_form(logged_in, path, {"_related": "1"})).status_code == 303
    path, _ = await _restore_scenario(logged_in, adapter, 60, "b")
    with count_queries() as large:
        assert (await post_form(logged_in, path, {"_related": "1"})).status_code == 303
    created = await _latest(adapter)
    assert len(created.changes) == 1 + 60 + 30
    assert large.count <= small.count + 4


async def test_a_large_restore_records_the_same_history(logged_in, adapter):
    path, digest = await _restore_scenario(logged_in, adapter, 7)
    assert (await post_form(logged_in, path, {"_related": "1"})).status_code == 303
    created = await _latest(adapter)
    assert digest(created) == "5cd33cab5eedbfca0bd929a522a2828d879c84071b2338d72b8935b9bdb13b17"


async def test_restoring_a_tag_linked_from_many_books_records_the_same_history(logged_in, adapter, count_queries):
    import hashlib
    import json

    from tests.app.models import Tag

    writer = await Author.create(name="Linked")
    shared = await Tag.create(name="shared")
    other = await Tag.create(name="other")
    for number in range(6):
        book = await Book.create(title=f"Linked {number}", isbn=f"l-{number}", price=Decimal("3.25"), status=Status.draft, author=writer)
        await book.tags.add(shared, *([other] if number % 2 else []))
    await _delete(logged_in, "/dev-admin/m/models.Tag", shared.id)
    deleted = await _latest(adapter)
    with count_queries() as counter:
        response = await post_form(logged_in, _undo("/dev-admin/m/models.Tag", shared.id, deleted.action_id, "restore"), {})
    assert response.status_code == 303
    created = await _latest(adapter)
    digest = hashlib.sha256(json.dumps(
        [(c.model_key, c.object_pk, c.object_repr, c.op, c.changes, c.snapshot, c.field_labels) for c in created.changes],
        sort_keys=True, default=str,
    ).encode()).hexdigest()
    assert digest == "7dc2cdf02be1049e6101c1495a7249c5b79b7e77f6849f8d57f2e013cd4e4b57"
    assert counter.count <= 40
