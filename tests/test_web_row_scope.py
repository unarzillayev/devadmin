import pytest

from devadmin.adapters.base import Filter
from tests.app.admin import BookAdmin
from tests.app.models import Book, Status
from tests.conftest import form_of, post_form

BOOK = "/dev-admin/m/models.Book"


class PublishedOnlyBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        return [Filter("status", "eq", Status.published)]


class RaisingFiltersBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        raise RuntimeError("host filter failed")


class UnknownFieldFiltersBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        return [Filter("nope", "eq", 1)]


class ScopeLeftAfterFirstLoadBookAdmin(BookAdmin):
    _calls = 0

    def get_queryset_filters(self, request):
        type(self)._calls += 1
        return [] if type(self)._calls == 1 else [Filter("status", "eq", Status.published)]


@pytest.fixture
def scoped(make_logged_in):
    return make_logged_in(overrides={"models.Book": PublishedOnlyBookAdmin})


@pytest.fixture
async def published(db, author):
    return await Book.create(title="Shown", isbn="p1", price=1, status=Status.published, author=author)


async def _unchanged(book) -> None:
    fresh = await Book.get_or_none(id=book.id)
    assert fresh is not None and fresh.title == book.title and fresh.status == book.status


async def test_change_page_of_a_row_outside_the_scope_is_404(scoped, book, adapter):
    assert (await scoped.get(f"{BOOK}/{book.id}/")).status_code == 404
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []


async def test_saving_a_row_outside_the_scope_is_404_and_writes_nothing(scoped, book, adapter):
    response = await post_form(scoped, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Changed"})
    assert response.status_code == 404
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []


async def test_delete_page_of_a_row_outside_the_scope_is_404(scoped, book, adapter):
    assert (await scoped.get(f"{BOOK}/{book.id}/delete")).status_code == 404
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []


async def test_deleting_a_row_outside_the_scope_is_404_and_deletes_nothing(scoped, book, adapter):
    response = await post_form(scoped, f"{BOOK}/{book.id}/delete", {})
    assert response.status_code == 404
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []


async def test_history_of_a_row_outside_the_scope_is_404(scoped, logged_in, book, adapter):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Edited"})
    assert len(await adapter.history.recent(0, 10)) == 1
    assert (await scoped.get(f"{BOOK}/{book.id}/history")).status_code == 404
    assert len(await adapter.history.recent(0, 10)) == 1


async def test_a_row_outside_the_scope_answers_like_a_missing_row(scoped, book):
    outside = await scoped.get(f"{BOOK}/{book.id}/")
    missing = await scoped.get(f"{BOOK}/99999/")
    assert outside.status_code == missing.status_code == 404 and outside.text == missing.text


async def test_rows_inside_the_scope_work_on_every_page(scoped, published, adapter):
    assert (await scoped.get(f"{BOOK}/{published.id}/")).status_code == 200
    saved = await post_form(scoped, f"{BOOK}/{published.id}/", {**form_of(published), "title": "Renamed"})
    assert saved.status_code == 303 and (await Book.get(id=published.id)).title == "Renamed"
    assert (await scoped.get(f"{BOOK}/{published.id}/history")).status_code == 200
    assert (await scoped.get(f"{BOOK}/{published.id}/delete")).status_code == 200
    deleted = await post_form(scoped, f"{BOOK}/{published.id}/delete", {})
    assert deleted.status_code == 303 and not await Book.filter(id=published.id).exists()
    assert [entry.kind for entry in await adapter.history.recent(0, 10)] == ["delete", "update"]


async def test_an_admin_without_filters_reaches_every_row(logged_in, book, published):
    for row in (book, published):
        assert (await logged_in.get(f"{BOOK}/{row.id}/")).status_code == 200
        assert (await logged_in.get(f"{BOOK}/{row.id}/delete")).status_code == 200
        assert (await logged_in.get(f"{BOOK}/{row.id}/history")).status_code == 200


async def test_an_edit_may_move_the_row_out_of_the_scope(scoped, published, adapter):
    response = await post_form(scoped, f"{BOOK}/{published.id}/", {**form_of(published), "status": "draft"})
    assert response.status_code == 303
    assert (await Book.get(id=published.id)).status == Status.draft
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "update" and set(entry.changes[0].changes) == {"status"}
    assert (await scoped.get(f"{BOOK}/{published.id}/")).status_code == 404


async def test_a_row_that_leaves_the_scope_before_the_save_is_not_written(make_logged_in, book, adapter):
    ScopeLeftAfterFirstLoadBookAdmin._calls = 0
    client = make_logged_in(overrides={"models.Book": ScopeLeftAfterFirstLoadBookAdmin})
    response = await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Changed"})
    assert response.status_code == 404
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []


async def test_a_row_that_leaves_the_scope_before_the_delete_is_not_deleted(make_logged_in, book, adapter):
    ScopeLeftAfterFirstLoadBookAdmin._calls = 0
    client = make_logged_in(overrides={"models.Book": ScopeLeftAfterFirstLoadBookAdmin})
    response = await post_form(client, f"{BOOK}/{book.id}/delete", {})
    assert response.status_code == 404
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []


@pytest.mark.parametrize(
    "admin_class, history_status", [(RaisingFiltersBookAdmin, 500), (UnknownFieldFiltersBookAdmin, 404)]
)
async def test_broken_host_filters_fail_like_the_list_page(make_logged_in, book, adapter, admin_class, history_status):
    client = make_logged_in(overrides={"models.Book": admin_class})
    assert (await client.get(f"{BOOK}/")).status_code == 500
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == history_status
    assert (await client.get(f"{BOOK}/{book.id}/")).status_code == 500
    assert (await client.get(f"{BOOK}/{book.id}/delete")).status_code == 500
    assert (await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "title": "X"})).status_code == 500
    assert (await post_form(client, f"{BOOK}/{book.id}/delete", {})).status_code == 500
    await _unchanged(book)
    assert await adapter.history.recent(0, 10) == []
