import re
from datetime import UTC, datetime
from decimal import Decimal
from html import unescape

import pytest
from tortoise import connections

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
    assert "Many-to-many links are not recorded in the history, so they are not restored." in text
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
    assert "Also restore the 3 rows removed with it and put back the 2 references that were cleared" in text
    assert 'name="_related" value="1" checked' in page.text and "Books (3)" in text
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
    assert f"The row it refers to (#{author.id}) does not exist. It was deleted by the same action" in text
    response = await post_form(logged_in, _undo(BOOK, book_id, deleted.action_id, "restore"), {})
    assert response.status_code == 400 and "Nothing was restored:" in response.text
    response = await post_form(logged_in, _undo(BOOK, book_id, deleted.action_id, "restore"), {"_related": "1"})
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
    response = await post_form(client, _undo("/dev-admin/m/kinds.Node", leaf.id, deleted.action_id, "restore"), {"_related": "1"})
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


async def test_restore_is_refused_when_the_key_exists_again(logged_in, book, author, adapter):
    await _delete(logged_in, BOOK, book.id)
    deleted = await _latest(adapter)
    await Book.create(id=book.id, title="Again", isbn="7", price=1, status="draft", author=author)
    path = _undo(BOOK, book.id, deleted.action_id, "restore")
    page = await logged_in.get(path)
    assert f"A row with the key {book.id} exists again." in _text(page) and "Yes, restore" not in page.text
    response = await post_form(logged_in, path, {})
    assert response.status_code == 400 and (await Book.get(id=book.id)).title == "Again"
    assert (await _latest(adapter)).action_id == deleted.action_id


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


async def test_a_required_sensitive_field_is_asked_for(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(sensitive_patterns=("password", "hash", "token", "state", "note"))
    preset = await Preset.create(state="done", note="secret note")
    await _delete(client, "/dev-admin/m/kinds.Preset", preset.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Preset", preset.id, deleted.action_id, "restore")
    page = await client.get(path)
    text = _text(page)
    assert "State not stored Sensitive, so its value was not stored; it gets its default." in text
    assert "Note not stored Sensitive, so its value was not stored; enter a value below." in text
    assert 'name="note"' in page.text and "secret note" not in page.text and "done" not in text
    response = await post_form(client, path, {"note": "typed"})
    assert response.status_code == 303, response.text
    restored = await Preset.get(id=preset.id)
    assert (restored.state, restored.note) == ("pending", "typed")
    assert (await _latest(adapter)).changes[0].changes["note"] == {"changed": True}


async def test_a_required_unstored_field_of_a_related_row_refuses_the_related_restore(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(sensitive_patterns=("password", "hash", "token", "name"))
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root)
    await _delete(client, "/dev-admin/m/kinds.Node", root.id)
    deleted = await _latest(adapter)
    path = _undo("/dev-admin/m/kinds.Node", root.id, deleted.action_id, "restore")
    page = await client.get(path)
    assert "Name: Sensitive, so its value was not stored, and the field is required." in _text(page)
    response = await post_form(client, path, {"name": "root again", "_related": "1"})
    assert response.status_code == 400 and not await Node.filter(id=child.id).exists()
    response = await post_form(client, path, {"name": "root again"})
    assert response.status_code == 303 and (await Node.get(id=root.id)).name == "root again"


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


async def test_a_model_with_its_own_save_model_is_not_restored(make_logged_in, author, adapter):
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Author": _SavingAuthorAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    page = await client.get(path)
    assert "are saved by their own save_model, which cannot be given the key to restore." in _text(page)
    assert "Yes, restore" not in page.text
    assert (await post_form(client, path, {})).status_code == 400
    assert not await Author.filter(id=author.id).exists()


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


async def test_a_required_field_missing_from_the_stored_row_is_asked_for(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    action_id = await _insert(adapter, [ChangeRecord(
        model_key="kinds.Preset", object_pk="12", object_repr="Preset #12", op="delete", changes={},
        snapshot={"id": 12, "state": "done"}, field_labels={},
    )], kind="delete")
    path = _undo("/dev-admin/m/kinds.Preset", 12, action_id, "restore")
    text = _text(await client.get(path))
    assert "Note Not in the stored row; enter a value below." in text
    assert "Serial Not in the stored row; it gets its default." in text
    assert (await post_form(client, path, {"note": "given"})).status_code == 303
    restored = await Preset.get(id=12)
    assert (restored.state, restored.note, restored.serial) == ("done", "given", 0)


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
    assert "The related rows cannot be restored; uncheck the box to restore only this row:" in text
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
    assert "put back the reference that was cleared" in text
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
    original = type(adapter).restore
    calls = []

    async def failing(self, model, data):
        calls.append(model)
        if model is Book and len(calls) > 2:
            raise IntegrityError("UNIQUE constraint failed: book.isbn")
        return await original(self, model, data)

    monkeypatch.setattr(type(adapter), "restore", failing)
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


async def test_a_reference_the_user_may_not_change_refuses_the_related_restore(
    make_logged_in, author_with_books_and_reviews, adapter
):
    author = author_with_books_and_reviews
    await _delete(make_logged_in(), AUTHOR, author.id)
    deleted = await _latest(adapter)
    client = make_logged_in(overrides={"models.Book": BookAdmin, "models.Review": _NoChangeReviewAdmin})
    path = _undo(AUTHOR, author.id, deleted.action_id, "restore")
    text = _text(await client.get(path))
    assert "Book: You are not allowed to change it." in text
    assert (await post_form(client, path, {"_related": "1"})).status_code == 400
    assert not await Author.filter(id=author.id).exists()
