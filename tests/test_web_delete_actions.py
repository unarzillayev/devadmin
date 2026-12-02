import re
from decimal import Decimal
from html import unescape
from html.parser import HTMLParser

import pytest
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse
from tortoise import connections
from tortoise.backends.base.client import TransactionalDBClient
from tortoise.exceptions import IntegrityError

from devadmin import ModelAdmin, action
from devadmin.adapters.base import Filter
from devadmin.web.views_delete import _selected_keys
from tests.app.admin import BookAdmin, BookAdminWithFailingAction, BookAdminWithPublish
from tests.app.kinds import CharKey, Link, Node
from tests.app.models import Account, Author, Book, Publisher, Review, Status, Tag
from tests.conftest import post_form


async def test_confirmation_lists_cascade_null_and_totals(logged_in, author_with_books_and_reviews):
    page = await logged_in.get(f"/dev-admin/m/models.Author/{author_with_books_and_reviews.id}/delete")
    assert "Books (3)" in page.text and "Reviews (2)" in page.text
    assert "will be deleted" in page.text and "will be unlinked" in page.text


async def test_delete_records_every_affected_row_in_one_action(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    response = await post_form(logged_in, f"/dev-admin/m/models.Author/{author.id}/delete", {})
    assert response.status_code == 303 and await Author.filter(id=author.id).count() == 0
    entries = await adapter.history.recent(0, 10)
    assert len(entries) == 1 and entries[0].kind == "delete"
    ops = sorted((c.model_key, c.op) for c in entries[0].changes)
    assert ops == [("models.Author", "delete")] + [("models.Book", "delete")] * 3 + [("models.Review", "update")] * 2
    review_change = next(c for c in entries[0].changes if c.model_key == "models.Review")
    assert review_change.changes["book"]["new"] is None and review_change.changes["book"]["old"]["pk"]
    assert next(c for c in entries[0].changes if c.model_key == "models.Book").snapshot["title"]


async def test_restricted_rows_block_the_delete(logged_in, publisher_with_book):
    page = await logged_in.get(f"/dev-admin/m/models.Publisher/{publisher_with_book.id}/delete")
    assert "cannot be deleted" in page.text
    assert (await post_form(logged_in, f"/dev-admin/m/models.Publisher/{publisher_with_book.id}/delete", {})).status_code == 400
    assert await Publisher.filter(id=publisher_with_book.id).exists()


async def test_too_large_a_cascade_is_refused(make_logged_in, author_with_30_books):
    client = make_logged_in(max_cascade_rows=10)
    page = await client.get(f"/dev-admin/m/models.Author/{author_with_30_books.id}/delete")
    assert "more than 10 rows" in page.text
    assert (await post_form(client, f"/dev-admin/m/models.Author/{author_with_30_books.id}/delete", {})).status_code == 400
    assert await Author.filter(id=author_with_30_books.id).exists()


async def test_delete_selected_uses_the_same_flow(logged_in, books, adapter):
    ids = [str(b.id) for b in books[:2]]
    await post_form(logged_in, "/dev-admin/m/models.Book/action", {"action": "delete_selected", "selected": ids, "confirmed": "1"})
    assert await Book.filter(id__in=ids).count() == 0
    assert len((await adapter.history.recent(0, 10))[0].changes) == 2


async def test_custom_action_is_recorded_from_a_reload(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": BookAdminWithPublish})
    await post_form(client, "/dev-admin/m/models.Book/action", {"action": "publish", "selected": [str(books[3].id)], "confirmed": "1"})
    entry = (await adapter.history.recent(0, 10))[0]
    assert entry.kind == "action" and entry.summary == "Publish selected books"
    assert entry.changes[0].changes["status"]["new"] == {"value": "published", "label": "published"}


async def test_failing_action_records_nothing(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": BookAdminWithFailingAction})
    response = await post_form(client, "/dev-admin/m/models.Book/action", {"action": "explode", "selected": [str(books[0].id)], "confirmed": "1"})
    assert response.status_code == 200 and 'Action "Explode" failed' in unescape(response.text)
    assert await adapter.history.recent(0, 10) == []


async def test_unknown_action_is_400(logged_in, books):
    assert (await post_form(logged_in, "/dev-admin/m/models.Book/action", {"action": "nope", "selected": ["1"]})).status_code == 400


# Helpers and override classes


AUTHOR = "/dev-admin/m/models.Author"
BOOK = "/dev-admin/m/models.Book"
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
}
_CALLS: list[str] = []


def _in_transaction() -> bool:
    return isinstance(connections.get("default"), TransactionalDBClient)


async def _broken_history(action, changes):
    raise RuntimeError("history store is down")


async def _new_book(author, number, publisher=None, title=None):
    return await Book.create(
        title=title or f"Book {number:02d}",
        isbn=f"isbn-{author.id}-{number:03d}",
        price=Decimal("10.00"),
        status=Status.draft,
        author=author,
        publisher=publisher,
    )


async def _flash(client, response) -> str:
    listing = await client.get(response.headers["location"])
    match = re.search(r'<p class="flash" role="status">(.*?)</p>', listing.text, re.S)
    return unescape(match[1]) if match else ""


def _assert_no_inline_code(page) -> None:
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page.text)
    assert not re.search(r"\sstyle=", page.text)
    assert not re.search(r"\son[a-z]+=", page.text)


class _FormDepth(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.depth = 0
        self.deepest = 0

    def handle_starttag(self, tag, attrs):
        if tag == "form":
            self.depth += 1
            self.deepest = max(self.deepest, self.depth)

    def handle_endtag(self, tag):
        if tag == "form":
            self.depth -= 1


async def _changes(adapter):
    entries = await adapter.history.recent(0, 10)
    return entries[0].changes if entries else []


class NoDeleteBookAdmin(BookAdmin):
    def has_delete_permission(self, request, obj=None):
        return False


class NoDeleteAuthorAdmin(ModelAdmin):
    def has_delete_permission(self, request, obj=None):
        return False


class LockedAuthorAdmin(ModelAdmin):
    def has_delete_permission(self, request, obj=None):
        return obj is None or obj.name != "Locked"


class SoftDeleteAccountAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        assert not _in_transaction()
        await Account.filter(id=obj.id).update(is_active=False)


class HardDeleteAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        assert not _in_transaction()
        _CALLS.append("service")
        await Author.filter(id=obj.id).delete()


class TransactionalHardDeleteAuthorAdmin(ModelAdmin):
    transactional = True

    async def delete_model(self, request, obj):
        assert _in_transaction()
        _CALLS.append("transactional")
        await Author.filter(id=obj.id).delete()


class FailingDeleteAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        raise RuntimeError("billing <service> is down\nTraceback detail that must not be shown")


class RefusingDeleteAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        raise HTTPException(409)


class IdleDeleteAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        return None


class RenamingPublisherAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Publisher.filter(id=obj.id).update(name="(gone)")


class NoChangeBookAdmin(BookAdminWithPublish):
    def has_change_permission(self, request, obj=None):
        return False


class PublishedOnlyBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        return [Filter("status", "eq", Status.published)]


class ConfirmingBookAdmin(BookAdmin):
    actions = ["publish"]

    @action(description="Publish with care", confirm=True)
    async def publish(self, request, objects):
        await Book.filter(id__in=[obj.id for obj in objects]).update(status=Status.published)


class SyncActionBookAdmin(BookAdmin):
    actions = ["touch"]

    @action(description="Touch")
    def touch(self, request, objects):
        _CALLS.extend(obj.title for obj in objects)


class ExportBookAdmin(BookAdmin):
    actions = ["export"]

    @action(description="Export", permission="view")
    async def export(self, request, objects):
        body = "\n".join(obj.title for obj in objects)
        return PlainTextResponse(body, headers={"content-disposition": 'attachment; filename="books.txt"'})


class TransactionalPublishBookAdmin(BookAdmin):
    actions = ["publish"]

    @action(description="Publish in one go", transactional=True)
    async def publish(self, request, objects):
        assert _in_transaction()
        await Book.filter(id__in=[obj.id for obj in objects]).update(status=Status.published)


class DeletingActionBookAdmin(BookAdmin):
    actions = ["drop_first"]

    @action(description="Drop the first")
    async def drop_first(self, request, objects):
        await Book.filter(id=objects[0].id).delete()


class HalfDoneBookAdmin(BookAdmin):
    actions = ["half"]

    @action(description="Half done")
    async def half(self, request, objects):
        await Book.filter(id=objects[0].id).update(title="Changed before the failure")
        raise RuntimeError("second step <failed>\nsecret detail")


class HalfDoneTransactionalBookAdmin(BookAdmin):
    actions = ["half"]

    @action(description="Half done", transactional=True)
    async def half(self, request, objects):
        await Book.filter(id=objects[0].id).update(title="Changed before the failure")
        raise RuntimeError("second step failed")


class ForbiddingActionBookAdmin(BookAdmin):
    actions = ["forbid"]

    @action(description="Forbid")
    async def forbid(self, request, objects):
        raise HTTPException(409)


# Single delete: data and history


async def test_delete_redirects_to_the_list_with_a_flash(logged_in, author_with_books_and_reviews):
    response = await post_form(logged_in, f"{AUTHOR}/{author_with_books_and_reviews.id}/delete", {})
    assert response.headers["location"] == "/dev-admin/m/models.Author/"
    assert await _flash(logged_in, response) == 'Author "Reviewed" was deleted, and 5 related rows.'


async def test_delete_history_content(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    first_book = await Book.get(author_id=author.id, title="Book 01")
    await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})
    [entry] = await adapter.history.recent(0, 10)
    assert entry.source == "panel" and entry.actor_repr == "root@b.uz" and entry.summary == ""
    author_change = next(c for c in entry.changes if c.model_key == "models.Author")
    assert author_change.snapshot == {"id": author.id, "name": "Reviewed", "bio": None}
    book_change = next(c for c in entry.changes if c.model_key == "models.Book" and c.object_pk == str(first_book.id))
    assert Decimal(book_change.snapshot.pop("price")) == Decimal("10.00")
    assert book_change.snapshot == {
        "id": first_book.id,
        "title": "Book 01",
        "isbn": first_book.isbn,
        "status": {"value": "draft", "label": "draft"},
        "published_on": None,
        "meta": None,
        "author": {"pk": author.id, "repr": "Reviewed"},
        "publisher": None,
        "tags": [],
    }
    review_change = next(c for c in entry.changes if c.model_key == "models.Review" and c.snapshot["body"] == "Great")
    assert review_change.op == "update"
    assert review_change.changes == {"book": {"old": {"pk": first_book.id, "repr": "Book 01"}, "new": None}}
    assert review_change.snapshot["book"] is None


async def test_failing_history_insert_keeps_every_row(logged_in, author_with_books_and_reviews, adapter, monkeypatch):
    author = author_with_books_and_reviews
    monkeypatch.setattr(adapter.history, "insert", _broken_history)
    response = await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 500 and "history store is down" not in response.text
    assert await Author.filter(id=author.id).exists()
    assert await Book.filter(author_id=author.id).count() == 3
    assert await Review.filter(book_id__isnull=False).count() == 2
    monkeypatch.undo()
    assert await adapter.history.recent(0, 10) == []


async def test_programming_error_in_the_delete_is_a_500_and_rolls_back(
    logged_in, author_with_books_and_reviews, adapter, monkeypatch
):
    author = author_with_books_and_reviews
    delete = adapter.delete

    async def broken(obj):
        await delete(obj)
        raise KeyError("bug")

    monkeypatch.setattr(adapter, "delete", broken)
    response = await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 500 and "bug" not in response.text
    assert await Author.filter(id=author.id).exists() and await Book.filter(author_id=author.id).count() == 3
    assert await adapter.history.recent(0, 10) == []


async def test_database_refusal_is_a_400_with_its_first_line(
    logged_in, author_with_books_and_reviews, adapter, monkeypatch
):
    author = author_with_books_and_reviews
    delete = adapter.delete

    async def refused(obj):
        await delete(obj)
        raise IntegrityError("violates <fk> constraint\nDETAIL: internals")

    monkeypatch.setattr(adapter, "delete", refused)
    response = await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 400
    assert "The database refused to delete this object: violates &lt;fk&gt; constraint" in response.text
    assert "internals" not in response.text and "Yes, delete" not in response.text
    assert await Author.filter(id=author.id).exists() and await Book.filter(author_id=author.id).count() == 3
    assert await adapter.history.recent(0, 10) == []


async def test_object_gone_between_get_and_post_is_404(logged_in, author_with_books_and_reviews, adapter):
    author = author_with_books_and_reviews
    assert (await logged_in.get(f"{AUTHOR}/{author.id}/delete")).status_code == 200
    await Author.filter(id=author.id).delete()
    assert (await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})).status_code == 404
    assert await adapter.history.recent(0, 10) == []


async def test_object_gone_during_the_post_is_404(logged_in, author, adapter, monkeypatch):
    atomic = adapter.atomic

    def racing():
        manager = atomic()

        class Racing:
            async def __aenter__(self):
                await Author.filter(id=author.id).delete()
                return await manager.__aenter__()

            async def __aexit__(self, *exc):
                return await manager.__aexit__(*exc)

        return Racing()

    monkeypatch.setattr(adapter, "atomic", racing)
    assert (await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})).status_code == 404
    assert await adapter.history.recent(0, 10) == []


async def test_post_collects_again_and_refuses_a_delete_that_became_blocked(logged_in, author, adapter):
    house = await Publisher.create(name="Fresh House")
    page = await logged_in.get(f"/dev-admin/m/models.Publisher/{house.id}/delete")
    assert "Yes, delete" in page.text
    await _new_book(author, 1, publisher=house)
    response = await post_form(logged_in, f"/dev-admin/m/models.Publisher/{house.id}/delete", {})
    assert response.status_code == 400 and "cannot be deleted" in response.text
    assert await Publisher.filter(id=house.id).exists()
    assert await adapter.history.recent(0, 10) == []


async def test_a_row_nulled_through_two_fields_records_both(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    node = await Node.create(name="hub")
    link = await Link.create(target=node, reset=node)
    response = await post_form(client, f"/dev-admin/m/kinds.Node/{node.id}/delete", {})
    assert response.status_code == 303
    changes = await _changes(adapter)
    link_change = next(c for c in changes if c.model_key == "kinds.Link")
    assert link_change.op == "update" and link_change.object_pk == str(link.id)
    assert link_change.changes == {
        "target": {"old": {"pk": node.id, "repr": "hub"}, "new": None},
        "reset": {"old": {"pk": node.id, "repr": "hub"}, "new": None},
    }


async def test_sensitive_field_of_a_cascaded_row_is_masked(make_logged_in, author_with_books_and_reviews, adapter):
    patterns = ("password", "secret", "token", "hash", "isbn")
    client = make_logged_in(overrides={}, sensitive_patterns=patterns)
    await post_form(client, f"{AUTHOR}/{author_with_books_and_reviews.id}/delete", {})
    book_changes = [c for c in await _changes(adapter) if c.model_key == "models.Book"]
    assert len(book_changes) == 3
    assert all(c.snapshot["isbn"] == {"sensitive": True} for c in book_changes)
    assert all(c.field_labels["isbn"]["sensitive"] is True for c in book_changes)


async def test_cascaded_rows_of_an_excluded_model_are_shown_as_text_and_recorded(
    make_logged_in, author_with_books_and_reviews, adapter
):
    patterns = ("password", "secret", "token", "hash", "isbn")
    client = make_logged_in(overrides={}, exclude_models=["models.Book"], sensitive_patterns=patterns)
    author = author_with_books_and_reviews
    page = await client.get(f"{AUTHOR}/{author.id}/delete")
    assert "Book (3)" in page.text and "<li>Book 01</li>" in page.text and "/m/models.Book/" not in page.text
    assert "Yes, delete" in page.text
    assert (await post_form(client, f"{AUTHOR}/{author.id}/delete", {})).status_code == 303
    book_changes = [c for c in await _changes(adapter) if c.model_key == "models.Book"]
    assert len(book_changes) == 3 and all(c.snapshot["isbn"] == {"sensitive": True} for c in book_changes)


# Single delete: the page


async def test_confirmation_page_links_rows_and_marks_the_unlinked_ones(logged_in, author_with_books_and_reviews):
    author = author_with_books_and_reviews
    book = await Book.get(author_id=author.id, title="Book 01")
    review = await Review.get(book_id=book.id)
    page = await logged_in.get(f"{AUTHOR}/{author.id}/delete")
    assert f'<a href="/dev-admin/m/models.Book/{book.id}/">Book 01</a>' in page.text
    assert f'<a href="/dev-admin/m/models.Review/{review.id}/">Review #{review.id}</a>' in page.text
    assert page.text.count("(reference will be set to empty)") == 2
    assert f'action="/dev-admin/m/models.Author/{author.id}/delete"' in page.text
    assert f'href="/dev-admin/m/models.Author/{author.id}/">Cancel</a>' in page.text
    assert '<button type="submit" class="button danger">Yes, delete</button>' in page.text
    assert 'name="_csrf"' in page.text
    _assert_no_inline_code(page)
    for name, value in SECURITY_HEADERS.items():
        assert page.headers[name] == value


async def test_confirmation_lists_the_first_100_rows_per_model(logged_in, author):
    await Book.bulk_create(
        [
            Book(title=f"Bulk {n:03d}", isbn=f"bulk-{n:03d}", price=Decimal("1.00"), status=Status.draft, author=author)
            for n in range(105)
        ]
    )
    page = await logged_in.get(f"{AUTHOR}/{author.id}/delete")
    assert "Books (105)" in page.text and "and 5 more" in page.text
    assert len(re.findall(r'href="/dev-admin/m/models\.Book/[0-9]+/"', page.text)) == 100


async def test_a_full_blocking_list_says_at_least(logged_in, author):
    house = await Publisher.create(name="Big House")
    await Book.bulk_create(
        [
            Book(title=f"B{n}", isbn=f"big-{n:03d}", price=Decimal("1.00"), status=Status.draft, author=author, publisher=house)
            for n in range(101)
        ]
    )
    page = await logged_in.get(f"/dev-admin/m/models.Publisher/{house.id}/delete")
    assert "cannot be deleted, because at least 100 rows refer to it" in page.text
    assert "Yes, delete" not in page.text


async def test_blocked_page_offers_no_confirm_button(logged_in, publisher_with_book):
    page = await logged_in.get(f"/dev-admin/m/models.Publisher/{publisher_with_book.id}/delete")
    assert page.status_code == 200 and "1 row refers to it" in page.text
    assert "Yes, delete" not in page.text and 'method="post" action="/dev-admin/m/models.Publisher' not in page.text
    assert "Book 01" in page.text


async def test_too_many_page_lists_totals_and_no_button(make_logged_in, author_with_30_books):
    client = make_logged_in(max_cascade_rows=10)
    page = await client.get(f"{AUTHOR}/{author_with_30_books.id}/delete")
    assert "Books (11)" in page.text and "belongs in a script" in page.text and "Yes, delete" not in page.text
    response = await post_form(client, f"{AUTHOR}/{author_with_30_books.id}/delete", {})
    assert "more than 10 rows" in response.text
    assert await Book.filter(author_id=author_with_30_books.id).count() == 30


async def test_exact_fit_under_the_limit_is_allowed(make_logged_in, author_with_books_and_reviews):
    client = make_logged_in(max_cascade_rows=5)
    response = await post_form(client, f"{AUTHOR}/{author_with_books_and_reviews.id}/delete", {})
    assert response.status_code == 303


@pytest.mark.parametrize(
    "options",
    [{"read_only_models": ["models.Book"]}, {"overrides": {"models.Book": NoDeleteBookAdmin}}],
    ids=["read_only", "no_permission"],
)
async def test_cascading_into_a_model_the_user_may_not_delete_is_refused(
    make_logged_in, author_with_books_and_reviews, adapter, options
):
    client = make_logged_in(**options)
    author = author_with_books_and_reviews
    page = await client.get(f"{AUTHOR}/{author.id}/delete")
    message = "Deleting this would also delete Books, which you are not allowed to delete."
    assert message in page.text and "Yes, delete" not in page.text
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 400 and message in response.text
    assert await Author.filter(id=author.id).exists() and await Book.filter(author_id=author.id).count() == 3
    assert await adapter.history.recent(0, 10) == []


async def test_markup_is_escaped_on_the_pages_and_in_the_flash(logged_in, adapter):
    writer = await Author.create(name="<b>writer</b>")
    await _new_book(writer, 1, title="<i>book</i>")
    house = await Publisher.create(name="<u>house</u>")
    await _new_book(writer, 2, publisher=house, title="<s>held</s>")
    blocked = await logged_in.get(f"/dev-admin/m/models.Publisher/{house.id}/delete")
    assert "&lt;u&gt;house&lt;/u&gt;" in blocked.text and "&lt;s&gt;held&lt;/s&gt;" in blocked.text
    assert "<u>house</u>" not in blocked.text and "<s>held</s>" not in blocked.text
    await Book.filter(publisher_id=house.id).update(publisher_id=None)
    confirm = await logged_in.get(f"{AUTHOR}/{writer.id}/delete")
    assert "&lt;b&gt;writer&lt;/b&gt;" in confirm.text and "&lt;i&gt;book&lt;/i&gt;" in confirm.text
    assert "<b>writer</b>" not in confirm.text and "<i>book</i>" not in confirm.text
    response = await post_form(logged_in, f"{AUTHOR}/{writer.id}/delete", {})
    listing = await logged_in.get(response.headers["location"])
    assert "&lt;b&gt;writer&lt;/b&gt;" in listing.text and "<b>writer</b>" not in listing.text


async def test_long_repr_is_cut_in_the_flash(logged_in):
    writer = await Author.create(name="x" * 255)
    response = await post_form(logged_in, f"{AUTHOR}/{writer.id}/delete", {})
    assert await _flash(logged_in, response) == f'Author "{"x" * 99}…" was deleted.'


# Overridden delete_model


async def test_soft_delete_is_recorded_as_an_update(make_logged_in, plain_user, adapter):
    client = make_logged_in(overrides={"models.Account": SoftDeleteAccountAdmin})
    response = await post_form(client, f"/dev-admin/m/models.Account/{plain_user.id}/delete", {})
    assert response.status_code == 303
    assert await _flash(client, response) == 'Account "user@b.uz" was changed by its delete routine.'
    assert (await Account.get(id=plain_user.id)).is_active is False
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "delete" and [(c.op, c.changes) for c in entry.changes] == [
        ("update", {"is_active": {"old": True, "new": False}})
    ]
    assert entry.changes[0].snapshot["password_hash"] == {"sensitive": True}


async def test_hard_delete_override_records_what_really_happened(
    make_logged_in, author_with_books_and_reviews, adapter
):
    _CALLS.clear()
    client = make_logged_in(overrides={"models.Author": HardDeleteAuthorAdmin})
    author = author_with_books_and_reviews
    page = await client.get(f"{AUTHOR}/{author.id}/delete")
    assert "custom delete routine" in page.text and "Books (3)" in page.text
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 303 and _CALLS == ["service"]
    entries = await adapter.history.recent(0, 10)
    assert len(entries) == 1
    ops = sorted((c.model_key, c.op) for c in entries[0].changes)
    assert ops == [("models.Author", "delete")] + [("models.Book", "delete")] * 3 + [("models.Review", "update")] * 2
    review_change = next(c for c in entries[0].changes if c.model_key == "models.Review")
    assert review_change.changes["book"]["new"] is None


async def test_transactional_override_runs_inside_the_transaction(
    make_logged_in, author_with_books_and_reviews, adapter, monkeypatch
):
    _CALLS.clear()
    client = make_logged_in(overrides={"models.Author": TransactionalHardDeleteAuthorAdmin})
    author = author_with_books_and_reviews
    monkeypatch.setattr(adapter.history, "insert", _broken_history)
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 500 and _CALLS == ["transactional"]
    assert await Author.filter(id=author.id).exists() and await Book.filter(author_id=author.id).count() == 3
    monkeypatch.undo()
    assert (await post_form(client, f"{AUTHOR}/{author.id}/delete", {})).status_code == 303
    assert len(await _changes(adapter)) == 6


async def test_failing_override_shows_the_error_and_records_nothing(
    make_logged_in, author_with_books_and_reviews, adapter, caplog
):
    client = make_logged_in(overrides={"models.Author": FailingDeleteAuthorAdmin})
    author = author_with_books_and_reviews
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 400
    assert "Deleting failed: billing &lt;service&gt; is down</p>" in response.text
    assert "Traceback detail" not in response.text
    assert await Author.filter(id=author.id).exists()
    assert await adapter.history.recent(0, 10) == []
    assert any(record.exc_info and "billing" in str(record.exc_info[1]) for record in caplog.records)


async def test_http_exception_from_an_override_is_passed_on(make_logged_in, author, adapter):
    client = make_logged_in(overrides={"models.Author": RefusingDeleteAuthorAdmin})
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 409
    assert await adapter.history.recent(0, 10) == []


async def test_override_that_changes_nothing_records_nothing(make_logged_in, author, adapter):
    client = make_logged_in(overrides={"models.Author": IdleDeleteAuthorAdmin})
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 303
    assert await _flash(client, response) == 'Author "Leo Tolstoy": the delete routine changed nothing.'
    assert await adapter.history.recent(0, 10) == []


async def test_override_is_not_refused_by_blocking_rows(make_logged_in, publisher_with_book, adapter):
    client = make_logged_in(overrides={"models.Publisher": RenamingPublisherAdmin})
    house = publisher_with_book
    page = await client.get(f"/dev-admin/m/models.Publisher/{house.id}/delete")
    assert "Yes, delete" in page.text and "would prevent a plain delete" in page.text
    assert (await post_form(client, f"/dev-admin/m/models.Publisher/{house.id}/delete", {})).status_code == 303
    [change] = await _changes(adapter)
    assert change.op == "update" and change.changes == {"name": {"old": "Restricting House", "new": "(gone)"}}
    assert (await Publisher.get(id=house.id)).name == "(gone)"
    assert await Book.filter(publisher_id=house.id).count() == 1


async def test_override_is_still_refused_when_too_large(make_logged_in, author_with_30_books):
    client = make_logged_in(max_cascade_rows=10, overrides={"models.Author": HardDeleteAuthorAdmin})
    response = await post_form(client, f"{AUTHOR}/{author_with_30_books.id}/delete", {})
    assert response.status_code == 400 and "more than 10 rows" in response.text
    assert await Author.filter(id=author_with_30_books.id).exists()


# Permissions


async def test_delete_without_permission_is_404_on_get_and_403_on_post(make_logged_in, author):
    client = make_logged_in(overrides={"models.Author": NoDeleteAuthorAdmin})
    assert (await client.get(f"{AUTHOR}/{author.id}/delete")).status_code == 404
    assert (await post_form(client, f"{AUTHOR}/{author.id}/delete", {})).status_code == 403
    assert f"{AUTHOR}/{author.id}/delete" not in (await client.get(f"{AUTHOR}/{author.id}/")).text
    assert await Author.filter(id=author.id).exists()


async def test_object_dependent_delete_permission(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": LockedAuthorAdmin})
    locked = await Author.create(name="Locked")
    free = await Author.create(name="Free")
    assert (await client.get(f"{AUTHOR}/{locked.id}/delete")).status_code == 404
    assert (await post_form(client, f"{AUTHOR}/{locked.id}/delete", {})).status_code == 403
    data = {"action": "delete_selected", "selected": [str(free.id), str(locked.id)], "confirmed": "1"}
    assert (await post_form(client, f"{AUTHOR}/action", data)).status_code == 403
    assert await Author.filter(id__in=[locked.id, free.id]).count() == 2
    assert (await post_form(client, f"{AUTHOR}/{free.id}/delete", {})).status_code == 303
    assert len(await _changes(adapter)) == 1


async def test_read_only_model_cannot_be_deleted_from(make_logged_in, review, adapter):
    client = make_logged_in(read_only_models=["models.Review"])
    page = await client.get(f"/dev-admin/m/models.Review/{review.id}/")
    assert f"/m/models.Review/{review.id}/delete" not in page.text
    listing = await client.get("/dev-admin/m/models.Review/")
    assert 'name="selected"' not in listing.text and "delete_selected" not in listing.text
    assert (await client.get(f"/dev-admin/m/models.Review/{review.id}/delete")).status_code == 404
    assert (await post_form(client, f"/dev-admin/m/models.Review/{review.id}/delete", {})).status_code == 403
    data = {"action": "delete_selected", "selected": [str(review.id)], "confirmed": "1"}
    assert (await post_form(client, "/dev-admin/m/models.Review/action", data)).status_code == 400
    assert await Review.filter(id=review.id).exists()
    assert await adapter.history.recent(0, 10) == []


# Keys


async def test_a_row_keyed_delete_is_an_object(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    await CharKey.create(code="delete")
    await CharKey.create(code="action")
    assert (await client.get("/dev-admin/m/kinds.CharKey/delete/")).status_code == 200
    assert (await client.get("/dev-admin/m/kinds.CharKey/action/")).status_code == 200
    assert (await client.get("/dev-admin/m/kinds.CharKey/action")).status_code == 405
    page = await client.get("/dev-admin/m/kinds.CharKey/delete/delete")
    assert page.status_code == 200 and 'action="/dev-admin/m/kinds.CharKey/delete/delete"' in page.text
    assert (await post_form(client, "/dev-admin/m/kinds.CharKey/delete/delete", {})).status_code == 303
    assert not await CharKey.filter(code="delete").exists() and await CharKey.filter(code="action").exists()
    [change] = await _changes(adapter)
    assert (change.model_key, change.object_pk, change.op) == ("kinds.CharKey", "delete", "delete")


@pytest.mark.parametrize("pk", ["abc", "999999", "%00"])
async def test_bad_key_on_the_delete_page_is_404(logged_in, pk):
    assert (await logged_in.get(f"{AUTHOR}/{pk}/delete")).status_code == 404
    assert (await post_form(logged_in, f"{AUTHOR}/{pk}/delete", {})).status_code == 404


# Delete selected


async def test_delete_selected_needs_the_confirmation_step(logged_in, books, adapter):
    ids = [str(books[0].id), "0" + str(books[1].id), str(books[0].id)]
    page = await post_form(logged_in, f"{BOOK}/action", {"action": "delete_selected", "selected": ids})
    assert page.status_code == 200 and "Delete 2 books" in page.text and "Books (2)" in page.text
    assert page.text.count('name="selected"') == 2
    assert f'name="selected" value="{books[1].id}"' in page.text and f'value="0{books[1].id}"' not in page.text
    assert '<input type="hidden" name="confirmed" value="1">' in page.text
    assert 'action="/dev-admin/m/models.Book/action"' in page.text
    _assert_no_inline_code(page)
    assert await Book.filter(id__in=[books[0].id, books[1].id]).count() == 2
    assert await adapter.history.recent(0, 10) == []


async def test_delete_selected_flash_and_one_action(logged_in, books, adapter):
    data = {"action": "delete_selected", "selected": [str(books[0].id), str(books[3].id)], "confirmed": "1"}
    response = await post_form(logged_in, f"{BOOK}/action", data)
    assert response.status_code == 303 and await _flash(logged_in, response) == "2 books were deleted."
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "delete" and sorted(c.object_pk for c in entry.changes) == sorted(
        [str(books[0].id), str(books[3].id)]
    )


async def test_delete_selected_skips_rows_that_are_already_gone(logged_in, books, adapter):
    data = {"action": "delete_selected", "selected": [str(books[0].id), "999999"], "confirmed": "1"}
    assert (await post_form(logged_in, f"{BOOK}/action", data)).status_code == 303
    assert not await Book.filter(id=books[0].id).exists()
    assert len(await _changes(adapter)) == 1


async def test_selection_of_rows_that_are_all_gone(logged_in, books, adapter):
    data = {"action": "delete_selected", "selected": ["999998", "999999"], "confirmed": "1"}
    response = await post_form(logged_in, f"{BOOK}/action", data)
    assert response.status_code == 303
    assert await _flash(logged_in, response) == "None of the selected rows exist any more."
    assert await adapter.history.recent(0, 10) == []


async def test_delete_selected_is_one_transaction(logged_in, books, adapter, monkeypatch):
    delete = adapter.delete
    calls = []

    async def second_fails(obj):
        calls.append(obj.id)
        await delete(obj)
        if len(calls) == 2:
            raise IntegrityError("refused on the second row")

    monkeypatch.setattr(adapter, "delete", second_fails)
    data = {"action": "delete_selected", "selected": [str(books[0].id), str(books[1].id)], "confirmed": "1"}
    response = await post_form(logged_in, f"{BOOK}/action", data)
    assert response.status_code == 400 and len(calls) == 2
    assert "The database refused to delete the selected objects: refused on the second row" in response.text
    assert await Book.filter(id__in=[books[0].id, books[1].id]).count() == 2
    assert await adapter.history.recent(0, 10) == []


async def test_delete_selected_of_blocked_rows_is_refused(logged_in, publisher_with_book):
    other = await Publisher.create(name="Free House")
    data = {"action": "delete_selected", "selected": [str(publisher_with_book.id), str(other.id)]}
    page = await post_form(logged_in, "/dev-admin/m/models.Publisher/action", data)
    assert "cannot be deleted" in page.text and "rows refer to them" not in page.text
    response = await post_form(logged_in, "/dev-admin/m/models.Publisher/action", {**data, "confirmed": "1"})
    assert response.status_code == 400 and "cannot be deleted" in response.text
    assert await Publisher.all().count() == 2


async def test_delete_selected_collects_one_cascade_for_the_whole_selection(logged_in, books, adapter):
    review = await Review.create(body="On two", rating=1, book=books[0])
    authors = [str(books[0].author_id), str(books[2].author_id)]
    page = await post_form(logged_in, f"{AUTHOR}/action", {"action": "delete_selected", "selected": authors})
    assert "Books (5)" in page.text and "Reviews (1)" in page.text
    response = await post_form(logged_in, f"{AUTHOR}/action", {"action": "delete_selected", "selected": authors, "confirmed": "1"})
    assert response.status_code == 303
    ops = sorted((c.model_key, c.op) for c in await _changes(adapter))
    assert ops == [("models.Author", "delete")] * 2 + [("models.Book", "delete")] * 5 + [("models.Review", "update")]
    assert (await Review.get(id=review.id)).book_id is None


# Action validation


async def test_an_action_the_user_may_not_run_is_400(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": NoChangeBookAdmin})
    listing = await client.get(f"{BOOK}/")
    assert 'value="publish"' not in listing.text and 'value="delete_selected"' in listing.text
    data = {"action": "publish", "selected": [str(books[3].id)], "confirmed": "1"}
    response = await post_form(client, f"{BOOK}/action", data)
    assert response.status_code == 400 and "Choose one of the listed actions." in response.text
    assert (await Book.get(id=books[3].id)).status == Status.draft


@pytest.mark.parametrize(
    ("selected", "message"),
    [
        ([], "Select at least one row."),
        (["1" * 600], "A selected row key is not valid."),
        (["abc"], "A selected row key is not valid."),
        (["1.5"], "A selected row key is not valid."),
    ],
    ids=["none", "too_long", "malformed", "decimal"],
)
async def test_bad_selections_are_400(logged_in, books, adapter, selected, message):
    data = {"action": "delete_selected", "selected": selected, "confirmed": "1"}
    response = await post_form(logged_in, f"{BOOK}/action", data)
    assert response.status_code == 400 and message in response.text
    assert await Book.all().count() == 5 and await adapter.history.recent(0, 10) == []


async def test_more_than_1000_selected_keys_are_refused_unread(logged_in, books, adapter):
    data = {"action": "delete_selected", "selected": [str(books[0].id)] * 1001, "confirmed": "1"}
    response = await post_form(logged_in, f"{BOOK}/action", data)
    assert response.status_code == 400 and "The form could not be read." in response.text
    assert await Book.all().count() == 5 and await adapter.history.recent(0, 10) == []
    assert _selected_keys(None, None, ["1"] * 1001) == "Select at most 1000 rows."
    assert _selected_keys(None, None, [None]) == "A selected row key is not valid."


async def test_missing_action_is_400(logged_in, books):
    assert (await post_form(logged_in, f"{BOOK}/action", {"selected": [str(books[0].id)]})).status_code == 400


async def test_too_long_character_key_is_400(make_kinds_logged_in):
    client = make_kinds_logged_in()
    await CharKey.create(code="k1")
    data = {"action": "delete_selected", "selected": ["k" * 11], "confirmed": "1"}
    assert (await post_form(client, "/dev-admin/m/kinds.CharKey/action", data)).status_code == 400
    assert await CharKey.filter(code="k1").exists()


async def test_rows_hidden_by_the_queryset_filters_cannot_be_acted_on(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": PublishedOnlyBookAdmin})
    data = {"action": "delete_selected", "selected": [str(books[3].id)], "confirmed": "1"}
    response = await post_form(client, f"{BOOK}/action", data)
    assert await _flash(client, response) == "None of the selected rows exist any more."
    assert await Book.filter(id=books[3].id).exists()
    assert await adapter.history.recent(0, 10) == []


async def test_get_on_the_action_url_is_405(logged_in):
    assert (await logged_in.get(f"{BOOK}/action")).status_code == 405


async def test_redirect_keeps_a_valid_list_query(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": BookAdminWithPublish})
    data = {"action": "publish", "selected": [str(books[3].id)], "list_query": "status=draft&o=-2"}
    response = await post_form(client, f"{BOOK}/action", data)
    assert response.headers["location"] == "/dev-admin/m/models.Book/?status=draft&o=-2"
    data["list_query"] = "nope=1"
    response = await post_form(client, f"{BOOK}/action", data)
    assert response.headers["location"] == "/dev-admin/m/models.Book/"


# Custom actions


async def test_confirm_action_asks_first(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": ConfirmingBookAdmin})
    data = {"action": "publish", "selected": [str(books[3].id)]}
    page = await post_form(client, f"{BOOK}/action", data)
    assert page.status_code == 200 and "Yes, run it" in page.text and "The Idiot" in page.text
    assert '<input type="hidden" name="action" value="publish">' in page.text
    _assert_no_inline_code(page)
    assert (await Book.get(id=books[3].id)).status == Status.draft
    response = await post_form(client, f"{BOOK}/action", {**data, "confirmed": "1"})
    assert response.status_code == 303
    assert await _flash(client, response) == "Publish with care: 1 row changed."
    assert (await Book.get(id=books[3].id)).status == Status.published


async def test_sync_action_that_changes_nothing_records_nothing(make_logged_in, books, adapter):
    _CALLS.clear()
    client = make_logged_in(overrides={"models.Book": SyncActionBookAdmin})
    data = {"action": "touch", "selected": [str(books[0].id), str(books[1].id)]}
    response = await post_form(client, f"{BOOK}/action", data)
    assert _CALLS == ["War and Peace", "Anna Karenina"]
    assert await _flash(client, response) == "Touch: nothing changed."
    assert await adapter.history.recent(0, 10) == []


async def test_async_action_records_one_update_per_changed_row(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": BookAdminWithPublish})
    data = {"action": "publish", "selected": [str(books[0].id), str(books[3].id), str(books[4].id)]}
    response = await post_form(client, f"{BOOK}/action", data)
    assert await _flash(client, response) == "Publish selected books: 2 rows changed."
    [entry] = await adapter.history.recent(0, 10)
    assert entry.source == "panel" and sorted(c.object_pk for c in entry.changes) == sorted(
        [str(books[3].id), str(books[4].id)]
    )
    assert all(c.op == "update" for c in entry.changes)


async def test_action_returning_a_response_passes_it_through(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": ExportBookAdmin})
    response = await post_form(client, f"{BOOK}/action", {"action": "export", "selected": [str(books[1].id)]})
    assert response.status_code == 200 and response.text == "Anna Karenina"
    assert response.headers["content-disposition"] == 'attachment; filename="books.txt"'
    assert response.headers["x-frame-options"] == "DENY"


async def test_transactional_action_rolls_back_with_its_history(make_logged_in, books, adapter, monkeypatch):
    client = make_logged_in(overrides={"models.Book": TransactionalPublishBookAdmin})
    monkeypatch.setattr(adapter.history, "insert", _broken_history)
    response = await post_form(client, f"{BOOK}/action", {"action": "publish", "selected": [str(books[3].id)]})
    assert response.status_code == 500
    assert (await Book.get(id=books[3].id)).status == Status.draft


async def test_action_deleting_a_row_records_a_delete(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": DeletingActionBookAdmin})
    data = {"action": "drop_first", "selected": [str(books[1].id), str(books[3].id)]}
    response = await post_form(client, f"{BOOK}/action", data)
    assert response.status_code == 303
    [change] = await _changes(adapter)
    assert (change.op, change.object_pk, change.snapshot["title"]) == ("delete", str(books[1].id), "Anna Karenina")


async def test_failing_unwrapped_action_says_changes_may_remain(make_logged_in, books, adapter, caplog):
    client = make_logged_in(overrides={"models.Book": HalfDoneBookAdmin})
    response = await post_form(client, f"{BOOK}/action", {"action": "half", "selected": [str(books[0].id)]})
    text = unescape(response.text)
    assert response.status_code == 200
    assert 'Action "Half done" failed: second step <failed> Some changes may have been applied.' in text
    assert "secret detail" not in text and "second step <failed>" not in response.text
    assert (await Book.get(id=books[0].id)).title == "Changed before the failure"
    assert await adapter.history.recent(0, 10) == []
    assert any(record.exc_info and "second step" in str(record.exc_info[1]) for record in caplog.records)


async def test_failing_transactional_action_is_rolled_back(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": HalfDoneTransactionalBookAdmin})
    response = await post_form(client, f"{BOOK}/action", {"action": "half", "selected": [str(books[0].id)]})
    text = unescape(response.text)
    assert response.status_code == 200 and 'Action "Half done" failed: second step failed' in text
    assert "Some changes may have been applied." not in text
    assert (await Book.get(id=books[0].id)).title == "War and Peace"
    assert await adapter.history.recent(0, 10) == []


async def test_http_exception_from_an_action_is_passed_on(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": ForbiddingActionBookAdmin})
    response = await post_form(client, f"{BOOK}/action", {"action": "forbid", "selected": [str(books[0].id)]})
    assert response.status_code == 409


# The list page


async def test_list_page_has_a_selection_column_and_an_action_bar(logged_in, books):
    page = await logged_in.get(f"{BOOK}/")
    assert page.text.count('type="checkbox" name="selected"') == 5
    assert f'<input type="checkbox" name="selected" value="{books[0].id}" aria-label="Select row {books[0].id}">' in page.text
    assert '<input type="checkbox" class="select-all" aria-label="Select all rows on this page" hidden>' in page.text
    assert '<option value="delete_selected">Delete selected books</option>' in page.text
    assert 'action="/dev-admin/m/models.Book/action"' in page.text and 'name="list_query"' in page.text
    reader = _FormDepth()
    reader.feed(page.text)
    assert reader.deepest == 1
    _assert_no_inline_code(page)


async def test_list_page_without_actions_has_no_selection(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": NoDeleteBookAdmin})
    page = await client.get(f"{BOOK}/")
    assert 'name="selected"' not in page.text and 'name="action"' not in page.text
    assert "select-all" not in page.text


async def test_list_query_carries_the_current_filters(logged_in, books):
    page = await logged_in.get(f"{BOOK}/?status=draft")
    assert '<input type="hidden" name="list_query" value="status=draft">' in page.text


class LockedPublishBookAdmin(BookAdminWithPublish):
    def has_change_permission(self, request, obj=None):
        return obj is None or obj.title != "The Idiot"


async def test_custom_action_checks_its_permission_per_object(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": LockedPublishBookAdmin})
    data = {"action": "publish", "selected": [str(books[4].id), str(books[3].id)]}
    assert (await post_form(client, f"{BOOK}/action", data)).status_code == 403
    assert await Book.filter(id__in=[books[3].id, books[4].id], status=Status.draft).count() == 2
    assert await adapter.history.recent(0, 10) == []


# An override that fails part-way


class PartlyFailingAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        if obj.name == "Failing":
            raise RuntimeError("the <second> delete failed\nsecret detail")
        await Author.filter(id=obj.id).delete()


class PartlyForbiddingAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        if obj.name == "Failing":
            raise HTTPException(409)
        await Author.filter(id=obj.id).delete()


class TransactionalPartlyFailingAuthorAdmin(PartlyFailingAuthorAdmin):
    transactional = True


class RenameThenFailAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Author.filter(id=obj.id).update(name="Retired")
        raise RuntimeError("then it failed")


async def _two_authors():
    first = await Author.create(name="First")
    child = await _new_book(first, 1)
    failing = await Author.create(name="Failing")
    return first, child, failing


async def test_a_selection_that_fails_part_way_records_what_was_already_deleted(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": PartlyFailingAuthorAdmin})
    first, child, failing = await _two_authors()
    data = {"action": "delete_selected", "selected": [str(first.id), str(failing.id)], "confirmed": "1"}
    response = await post_form(client, f"{AUTHOR}/action", data)
    assert response.status_code == 400
    assert (
        "Deleting failed: the &lt;second&gt; delete failed. 1 object was already deleted"
        " and 1 related row was changed or removed before the error."
        in response.text
    )
    assert "secret detail" not in response.text
    assert not await Author.filter(id=first.id).exists() and not await Book.filter(id=child.id).exists()
    assert await Author.filter(id=failing.id).exists()
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "delete" and entry.summary == "delete (failed part-way)"
    assert sorted((c.model_key, c.object_pk, c.op) for c in entry.changes) == [
        ("models.Author", str(first.id), "delete"),
        ("models.Book", str(child.id), "delete"),
    ]


async def test_an_http_exception_part_way_is_passed_on_after_recording(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": PartlyForbiddingAuthorAdmin})
    first, child, failing = await _two_authors()
    data = {"action": "delete_selected", "selected": [str(first.id), str(failing.id)], "confirmed": "1"}
    assert (await post_form(client, f"{AUTHOR}/action", data)).status_code == 409
    assert not await Author.filter(id=first.id).exists() and not await Book.filter(id=child.id).exists()
    assert (await Author.get(id=failing.id)).name == "Failing"
    [entry] = await adapter.history.recent(0, 10)
    assert entry.summary == "delete (failed part-way)"
    assert sorted((c.model_key, c.object_pk, c.op) for c in entry.changes) == [
        ("models.Author", str(first.id), "delete"),
        ("models.Book", str(child.id), "delete"),
    ]


async def test_a_transactional_override_failing_part_way_rolls_everything_back(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": TransactionalPartlyFailingAuthorAdmin})
    first, child, failing = await _two_authors()
    data = {"action": "delete_selected", "selected": [str(first.id), str(failing.id)], "confirmed": "1"}
    response = await post_form(client, f"{AUTHOR}/action", data)
    assert response.status_code == 400 and "before the error" not in response.text
    assert await Author.filter(id__in=[first.id, failing.id]).count() == 2 and await Book.filter(id=child.id).exists()
    assert await adapter.history.recent(0, 10) == []


async def test_a_single_override_that_changes_the_row_and_then_fails_records_the_change(
    make_logged_in, author, adapter
):
    client = make_logged_in(overrides={"models.Author": RenameThenFailAuthorAdmin})
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 400
    assert "Deleting failed: then it failed. 1 object was changed before the error." in response.text
    assert (await Author.get(id=author.id)).name == "Retired"
    [entry] = await adapter.history.recent(0, 10)
    assert entry.summary == "delete (failed part-way)"
    assert [(c.op, c.changes) for c in entry.changes] == [("update", {"name": {"old": "Leo Tolstoy", "new": "Retired"}})]


# Many-to-many links


async def test_deleting_a_linked_tag_lists_its_links(logged_in, books, adapter):
    classic = await Tag.get(name="classic")
    page = await logged_in.get(f"/dev-admin/m/models.Tag/{classic.id}/delete")
    assert "2 links between Books and Tags will be removed" in page.text
    assert "The links of each deleted object are recorded in its history, up to 500 per field" in page.text
    assert "No other rows are affected." not in page.text and "Yes, delete" in page.text
    response = await post_form(logged_in, f"/dev-admin/m/models.Tag/{classic.id}/delete", {})
    assert await _flash(logged_in, response) == 'Tag "classic" was deleted.'
    changes = await _changes(adapter)
    assert [(c.model_key, c.op) for c in changes] == [("models.Tag", "delete")]
    assert changes[0].changes == {"linked_from": [{"model": "models.Book", "field": "tags", "rows": [
        {"pk": books[0].id, "repr": "War and Peace"}, {"pk": books[2].id, "repr": "Crime and Punishment"},
    ]}]}
    assert not await Tag.filter(id=classic.id).exists()
    assert await _link_rows(classic.id) == 0
    assert [tag.name for tag in await books[0].tags.all()] == ["russian"]


async def _link_rows(tag_id) -> int:
    connection = connections.get("default")
    through = Book._meta.fields_map["tags"].through
    marker = "?" if connection.capabilities.dialect == "sqlite" else "$1"
    rows = await connection.execute_query_dict(f'SELECT COUNT(*) AS n FROM "{through}" WHERE "tag_id" = {marker}', [tag_id])
    return rows[0]["n"]


async def test_an_object_without_relations_says_nothing_else_is_affected(logged_in, db):
    lonely = await Tag.create(name="lonely")
    page = await logged_in.get(f"/dev-admin/m/models.Tag/{lonely.id}/delete")
    assert "No other rows are affected." in page.text and "link" not in page.text.split("<main")[1].lower()


async def test_delete_selected_sums_the_links_of_the_selection(logged_in, books):
    tags = [str((await Tag.get(name=name)).id) for name in ("classic", "russian")]
    page = await post_form(logged_in, "/dev-admin/m/models.Tag/action", {"action": "delete_selected", "selected": tags})
    assert "3 links between Books and Tags will be removed" in page.text


async def test_links_of_cascaded_rows_are_listed(logged_in, books):
    page = await logged_in.get(f"{AUTHOR}/{books[0].author_id}/delete")
    assert "Books (3)" in page.text and "2 links between Books and Tags will be removed" in page.text


async def test_links_are_shown_when_the_delete_is_refused_and_use_keys_for_unregistered_models(
    make_logged_in, books
):
    client = make_logged_in(read_only_models=["models.Book"], exclude_models=["models.Tag"])
    page = await client.get(f"{AUTHOR}/{books[0].author_id}/delete")
    assert "which you are not allowed to delete" in page.text
    assert "2 links between Books and models.Tag will be removed" in page.text
    response = await post_form(client, f"{AUTHOR}/{books[0].author_id}/delete", {})
    assert response.status_code == 400 and "2 links between Books and models.Tag will be removed" in response.text


# Crafted confirmations of refused selections


async def test_a_confirmed_selection_that_is_too_large_changes_nothing(make_logged_in, author_with_30_books, adapter):
    client = make_logged_in(max_cascade_rows=10)
    data = {"action": "delete_selected", "selected": [str(author_with_30_books.id)], "confirmed": "1"}
    response = await post_form(client, f"{AUTHOR}/action", data)
    assert response.status_code == 400 and "more than 10 rows" in response.text
    assert await Book.filter(author_id=author_with_30_books.id).count() == 30
    assert await adapter.history.recent(0, 10) == []


async def test_a_confirmed_selection_cascading_into_a_forbidden_model_changes_nothing(
    make_logged_in, author_with_books_and_reviews, adapter
):
    client = make_logged_in(read_only_models=["models.Book"])
    author = author_with_books_and_reviews
    data = {"action": "delete_selected", "selected": [str(author.id)], "confirmed": "1"}
    response = await post_form(client, f"{AUTHOR}/action", data)
    assert response.status_code == 400 and "which you are not allowed to delete" in response.text
    assert await Author.filter(id=author.id).exists() and await Book.filter(author_id=author.id).count() == 3
    assert await adapter.history.recent(0, 10) == []


# An override that touches related rows


class ChildrenThenFailAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Book.filter(author_id=obj.id).delete()
        raise RuntimeError("parent delete failed")


class ChildrenThenSoftAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Book.filter(author_id=obj.id).delete()
        await Author.filter(id=obj.id).update(bio="retired")


class ChildrenOnlyAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Book.filter(author_id=obj.id).delete()


async def _author_with_two_books():
    parent = await Author.create(name="Parent")
    children = [await _new_book(parent, 1), await _new_book(parent, 2)]
    return parent, children


def _book_deletes(changes, children) -> bool:
    return sorted((c.model_key, c.object_pk, c.op) for c in changes if c.model_key == "models.Book") == sorted(
        ("models.Book", str(child.id), "delete") for child in children
    )


async def test_an_override_that_removes_children_and_then_fails_records_them(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": ChildrenThenFailAuthorAdmin})
    parent, children = await _author_with_two_books()
    response = await post_form(client, f"{AUTHOR}/{parent.id}/delete", {})
    assert response.status_code == 400
    assert (
        "Deleting failed: parent delete failed. 0 objects were deleted"
        " and 2 related rows were changed or removed before the error." in response.text
    )
    assert (await Author.get(id=parent.id)).name == "Parent"
    assert await Book.filter(author_id=parent.id).count() == 0
    [entry] = await adapter.history.recent(0, 10)
    assert entry.summary == "delete (failed part-way)" and len(entry.changes) == 2
    assert _book_deletes(entry.changes, children)
    assert all(c.snapshot["title"].startswith("Book 0") for c in entry.changes)


async def test_an_override_that_removes_children_and_soft_deletes_the_parent_records_both(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": ChildrenThenSoftAuthorAdmin})
    parent, children = await _author_with_two_books()
    response = await post_form(client, f"{AUTHOR}/{parent.id}/delete", {})
    assert response.status_code == 303
    assert await _flash(client, response) == (
        'Author "Parent" was changed by its delete routine; 2 related rows were changed or removed.'
    )
    assert (await Author.get(id=parent.id)).bio == "retired"
    assert await Book.filter(author_id=parent.id).count() == 0
    [entry] = await adapter.history.recent(0, 10)
    assert entry.summary == "" and len(entry.changes) == 3
    [update] = [c for c in entry.changes if c.model_key == "models.Author"]
    assert update.op == "update" and update.changes == {"bio": {"old": None, "new": "retired"}}
    assert _book_deletes(entry.changes, children)


async def test_an_override_that_removes_only_children_does_not_claim_nothing_changed(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": ChildrenOnlyAuthorAdmin})
    parent, children = await _author_with_two_books()
    response = await post_form(client, f"{AUTHOR}/{parent.id}/delete", {})
    assert response.status_code == 303
    flash = await _flash(client, response)
    assert flash == 'Author "Parent": the delete routine left it in place, but 2 related rows were changed or removed.'
    assert await Author.filter(id=parent.id).exists() and await Book.filter(author_id=parent.id).count() == 0
    [entry] = await adapter.history.recent(0, 10)
    assert len(entry.changes) == 2 and _book_deletes(entry.changes, children)


async def test_an_override_with_children_that_touches_nothing_records_nothing(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": IdleDeleteAuthorAdmin})
    parent, children = await _author_with_two_books()
    response = await post_form(client, f"{AUTHOR}/{parent.id}/delete", {})
    assert await _flash(client, response) == 'Author "Parent": the delete routine changed nothing.'
    assert await Author.filter(id=parent.id).exists() and await Book.filter(author_id=parent.id).count() == 2
    assert await adapter.history.recent(0, 10) == []


async def test_a_successful_post_counts_no_links(logged_in, books, adapter, monkeypatch):
    calls = []
    m2m_links = adapter.m2m_links

    async def spy(objs):
        calls.append(len(objs))
        return await m2m_links(objs)

    monkeypatch.setattr(adapter, "m2m_links", spy)
    classic = await Tag.get(name="classic")
    assert (await logged_in.get(f"/dev-admin/m/models.Tag/{classic.id}/delete")).status_code == 200
    assert calls == [1]
    response = await post_form(logged_in, f"/dev-admin/m/models.Tag/{classic.id}/delete", {})
    assert response.status_code == 303 and calls == [1]


# Blocking rows and counts on the override path


class ClearingPublisherAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Book.filter(publisher_id=obj.id).delete()
        await Publisher.filter(id=obj.id).delete()


class NodeDeletingAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Node.filter(id=obj.id).delete()


class RetireTargetAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        if obj.name == "Target":
            await Author.filter(id=obj.id).update(bio="retired")


class FlakyHistoryAuthorAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Author.filter(id=obj.id).delete()


async def test_an_override_that_clears_blocking_rows_records_them(make_logged_in, publisher_with_book, adapter):
    client = make_logged_in(overrides={"models.Publisher": ClearingPublisherAdmin})
    house = publisher_with_book
    first = await Book.get(publisher_id=house.id)
    second = await _new_book(await Author.get(id=first.author_id), 2, publisher=house)
    response = await post_form(client, f"/dev-admin/m/models.Publisher/{house.id}/delete", {})
    assert response.status_code == 303
    assert await _flash(client, response) == (
        'Publisher "Restricting House" was deleted; 2 related rows were changed or removed.'
    )
    assert not await Publisher.filter(id=house.id).exists()
    assert not await Book.filter(id__in=[first.id, second.id]).exists()
    [entry] = await adapter.history.recent(0, 10)
    assert sorted((c.model_key, c.object_pk, c.op) for c in entry.changes) == sorted(
        [
            ("models.Publisher", str(house.id), "delete"),
            ("models.Book", str(first.id), "delete"),
            ("models.Book", str(second.id), "delete"),
        ]
    )
    book_change = next(c for c in entry.changes if c.object_pk == str(first.id) and c.model_key == "models.Book")
    assert book_change.snapshot["publisher"] == {"pk": house.id, "repr": "Restricting House"}


async def test_a_selected_object_that_also_blocks_is_recorded_once(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(overrides={"kinds.Node": NodeDeletingAdmin})
    parent = await Node.create(name="parent")
    child = await Node.create(name="child", guard=parent)
    data = {"action": "delete_selected", "selected": [str(child.id), str(parent.id)], "confirmed": "1"}
    response = await post_form(client, "/dev-admin/m/kinds.Node/action", data)
    assert response.status_code == 303
    assert await Node.filter(id__in=[parent.id, child.id]).count() == 0
    [entry] = await adapter.history.recent(0, 10)
    assert sorted((c.model_key, c.object_pk, c.op) for c in entry.changes) == sorted(
        [("kinds.Node", str(parent.id), "delete"), ("kinds.Node", str(child.id), "delete")]
    )


async def test_override_counts_in_the_flash_come_from_what_was_observed(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": RetireTargetAuthorAdmin})
    authors = [await Author.create(name=name) for name in ("Target", "Other", "Third")]
    data = {"action": "delete_selected", "selected": [str(a.id) for a in authors], "confirmed": "1"}
    response = await post_form(client, f"{AUTHOR}/action", data)
    assert await _flash(client, response) == (
        "Of the 3 selected authors, 1 was changed and 2 were left unchanged by the delete routine."
    )
    assert await Author.filter(id__in=[a.id for a in authors]).count() == 3
    assert (await Author.get(id=authors[0].id)).bio == "retired"
    [entry] = await adapter.history.recent(0, 10)
    assert [(c.object_pk, c.op) for c in entry.changes] == [(str(authors[0].id), "update")]


async def test_several_objects_left_in_place_are_called_them(make_logged_in, adapter):
    client = make_logged_in(overrides={"models.Author": ChildrenOnlyAuthorAdmin})
    authors = [await Author.create(name=name) for name in ("One", "Two")]
    for author in authors:
        await _new_book(author, 1)
    data = {"action": "delete_selected", "selected": [str(a.id) for a in authors], "confirmed": "1"}
    response = await post_form(client, f"{AUTHOR}/action", data)
    assert await _flash(client, response) == (
        "2 authors: the delete routine left them in place, but 2 related rows were changed or removed."
    )
    assert await Author.filter(id__in=[a.id for a in authors]).count() == 2
    assert await Book.filter(author_id__in=[a.id for a in authors]).count() == 0


async def test_a_history_failure_after_the_routine_says_only_what_is_known(make_logged_in, author, adapter, monkeypatch, caplog):
    client = make_logged_in(overrides={"models.Author": FlakyHistoryAuthorAdmin})
    monkeypatch.setattr(adapter.history, "insert", _broken_history)
    response = await post_form(client, f"{AUTHOR}/{author.id}/delete", {})
    assert response.status_code == 303
    assert await _flash(client, response) == (
        'Author "Leo Tolstoy": the delete routine ran, but its history entry could not be written.'
    )
    assert not await Author.filter(id=author.id).exists()
    assert any("could not be written" in record.getMessage() for record in caplog.records)


class GuardClearingNodeAdmin(ModelAdmin):
    async def delete_model(self, request, obj):
        await Node.filter(guard_id=obj.id, hold_id__isnull=False).delete()
        await Node.filter(guard_id=obj.id).delete()
        await Node.filter(id=obj.id).delete()


async def test_a_deleted_blocking_row_lends_its_display_text_to_other_snapshots(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in(overrides={"kinds.Node": GuardClearingNodeAdmin})
    parent = await Node.create(name="parent")
    first = await Node.create(name="first", guard=parent)
    second = await Node.create(name="second", guard=parent, hold=first)
    response = await post_form(client, f"/dev-admin/m/kinds.Node/{parent.id}/delete", {})
    assert response.status_code == 303
    assert await Node.filter(id__in=[parent.id, first.id, second.id]).count() == 0
    [entry] = await adapter.history.recent(0, 10)
    assert sorted(c.object_pk for c in entry.changes) == sorted(str(node.id) for node in (parent, first, second))
    second_change = next(c for c in entry.changes if c.object_pk == str(second.id))
    assert second_change.snapshot["hold"] == {"pk": first.id, "repr": "first"}
    assert second_change.snapshot["guard"] == {"pk": parent.id, "repr": "parent"}


async def test_the_default_delete_flash_is_unchanged(logged_in, author_with_books_and_reviews):
    response = await post_form(logged_in, f"{AUTHOR}/{author_with_books_and_reviews.id}/delete", {})
    assert await _flash(logged_in, response) == 'Author "Reviewed" was deleted, and 5 related rows.'


# Links recorded by a delete


class HardDeleteBookAdmin(BookAdmin):
    async def delete_model(self, request, obj):
        await Book.filter(id=obj.id).delete()


async def test_a_delete_records_the_links_of_the_object_and_of_its_cascaded_rows(logged_in, books, adapter):
    classic, russian = await Tag.get(name="classic"), await Tag.get(name="russian")
    author = await books[0].author
    response = await post_form(logged_in, f"/dev-admin/m/models.Author/{author.id}/delete", {})
    assert response.status_code == 303
    changes = {(change.model_key, change.object_pk): change for change in await _changes(adapter)}
    war = changes[("models.Book", str(books[0].id))]
    assert war.snapshot["tags"] == [{"pk": classic.id, "repr": "classic"}, {"pk": russian.id, "repr": "russian"}]
    assert war.field_labels["tags"] == {"label": "Tags", "type": "m2m"}
    assert changes[("models.Book", str(books[1].id))].snapshot["tags"] == []
    assert "tags" not in changes[("models.Author", str(author.id))].snapshot


async def test_a_delete_selected_of_tags_records_the_links_to_each_tag(logged_in, books, adapter):
    tags = [await Tag.get(name=name) for name in ("classic", "russian")]
    response = await post_form(
        logged_in,
        "/dev-admin/m/models.Tag/action",
        {"action": "delete_selected", "selected": [str(tag.id) for tag in tags], "confirmed": "1"},
    )
    assert response.status_code == 303
    changes = {change.object_pk: change for change in await _changes(adapter)}
    assert changes[str(tags[0].id)].changes["linked_from"] == [{"model": "models.Book", "field": "tags", "rows": [
        {"pk": books[0].id, "repr": "War and Peace"}, {"pk": books[2].id, "repr": "Crime and Punishment"},
    ]}]
    assert changes[str(tags[1].id)].changes["linked_from"] == [
        {"model": "models.Book", "field": "tags", "rows": [{"pk": books[0].id, "repr": "War and Peace"}]}
    ]


async def test_an_overridden_delete_model_records_the_links_of_the_rows_it_removed(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": HardDeleteBookAdmin})
    response = await post_form(client, f"/dev-admin/m/models.Book/{books[0].id}/delete", {})
    assert response.status_code == 303
    [change] = await _changes(adapter)
    assert [item["repr"] for item in change.snapshot["tags"]] == ["classic", "russian"]


async def test_links_beyond_the_bound_are_recorded_as_a_count(logged_in, books, adapter, monkeypatch):
    import devadmin.web.links

    monkeypatch.setattr(devadmin.web.links, "MAX_LINKS", 1)
    classic = await Tag.get(name="classic")
    await post_form(logged_in, f"/dev-admin/m/models.Book/{books[0].id}/delete", {})
    [change] = await _changes(adapter)
    assert change.snapshot["tags"] == {"count": 2}
    await post_form(logged_in, f"/dev-admin/m/models.Tag/{classic.id}/delete", {})
    [tag_change] = await _changes(adapter)
    assert tag_change.changes["linked_from"] == [
        {"model": "models.Book", "field": "tags", "rows": [{"pk": books[2].id, "repr": "Crime and Punishment"}]}
    ]


async def test_sensitive_links_are_marked_and_not_stored(make_logged_in, books, adapter):
    client = make_logged_in(sensitive_patterns=("password", "secret", "token", "hash", "tags"))
    classic = await Tag.get(name="classic")
    await post_form(client, f"/dev-admin/m/models.Book/{books[0].id}/delete", {})
    [change] = await _changes(adapter)
    assert change.snapshot["tags"] == {"sensitive": True}
    await post_form(client, f"/dev-admin/m/models.Tag/{classic.id}/delete", {})
    [tag_change] = await _changes(adapter)
    assert "linked_from" not in tag_change.changes


async def test_self_referential_links_are_recorded_on_both_sides(make_kinds_logged_in, adapter):
    from tests.app.kinds import Peer

    client = make_kinds_logged_in()
    ann, bob = await Peer.create(name="ann"), await Peer.create(name="bob")
    await ann.friends.add(bob)
    await bob.friends.add(ann)
    response = await post_form(client, f"/dev-admin/m/kinds.Peer/{ann.id}/delete", {})
    assert response.status_code == 303
    [change] = await _changes(adapter)
    assert change.snapshot["friends"] == [{"pk": bob.id, "repr": "bob"}]
    assert change.changes["linked_from"] == [
        {"model": "kinds.Peer", "field": "friends", "rows": [{"pk": bob.id, "repr": "bob"}]}
    ]
    assert await bob.friends.all() == []


async def test_a_delete_stops_recording_links_past_the_cap_and_says_so(logged_in, books, adapter, monkeypatch):
    import devadmin.web.links

    monkeypatch.setattr(devadmin.web.links, "MAX_RECORDED_LINKS", 2)
    third = await Tag.create(name="third")
    await books[1].tags.add(third)
    await books[4].tags.add(third)
    author = await books[0].author
    response = await post_form(logged_in, f"/dev-admin/m/models.Author/{author.id}/delete", {})
    assert response.status_code == 303
    entry = (await adapter.history.recent(0, 1))[0]
    changes = {(change.model_key, change.object_pk): change for change in entry.changes}
    assert len(changes[("models.Book", str(books[0].id))].snapshot["tags"]) == 2
    assert "tags" not in changes[("models.Book", str(books[1].id))].snapshot
    assert entry.meta["links_unrecorded"] == [["models.Book", str(books[1].id)], ["models.Book", str(books[4].id)]]
    page = await logged_in.get(f"/dev-admin/m/models.Book/{books[1].id}/history/{entry.action_id}/restore")
    assert "the delete reached its limit of 20000 recorded links" in unescape(page.text)
    assert "Links were not recorded for this entry" not in page.text


async def test_stored_link_names_are_cut(logged_in, author, adapter):
    book = await Book.create(title="T", isbn="cut", price=1, status="draft", author=author)
    tag = await Tag.create(name="x" * 200)
    await book.tags.add(tag)
    await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/delete", {})
    [change] = await _changes(adapter)
    assert change.snapshot["tags"] == [{"pk": tag.id, "repr": "x" * 99 + "…"}]
