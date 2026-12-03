import os
import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from tortoise import connections
from tortoise.exceptions import IntegrityError

from devadmin.adapters.base import Choice, Filter, Order, Query, RejectedValue
from tests.app.kinds import CharKey, Document, Gadget, Pairing, Profile, Sticker
from tests.app.models import Author, Book, Publisher, Review, Status, Tag


def _query(filters=(), search=(), ordering=(), joins=()) -> Query:
    return Query(filters=list(filters), search=[list(group) for group in search], ordering=list(ordering), joins=list(joins))


async def _book(title: str, isbn: str, author: Author, **extra) -> Book:
    return await Book.create(title=title, isbn=isbn, price=Decimal("1"), status=Status.draft, author=author, **extra)


async def test_query_filters_orders_and_pages(db, adapter, books):
    q = Query(filters=[Filter("status", "eq", "published")], search=[], ordering=[Order("id", True)], joins=["author"])
    rows = await adapter.query(Book, q, offset=0, limit=2)
    assert [r.status for r in rows] == ["published", "published"]
    assert rows[0].id > rows[1].id
    assert rows[0].author.name


async def test_search_is_and_of_ors(db, adapter, books):
    q = Query(filters=[], search=[[Filter("title", "icontains", "war")], [Filter("author__name", "icontains", "tol")]], ordering=[], joins=[])
    assert await adapter.count(Book, q) == 1


async def test_search_treats_wildcards_literally(db, adapter, books):
    q = Query(filters=[], search=[[Filter("title", "icontains", "%")]], ordering=[], joins=[])
    assert await adapter.count(Book, q) == 0


async def test_create_update_delete_go_through_save(db, adapter, author):
    book = await adapter.create(Book, {"title": "N", "isbn": "9", "price": Decimal("1"), "status": "draft", "author": author.id})
    assert book.author_id == author.id
    await adapter.update(book, {"title": "M"})
    assert (await adapter.get(Book, book.id)).title == "M"
    await adapter.delete(book)
    assert await adapter.get(Book, book.id) is None


async def test_related_choices_is_limited(db, adapter, many_authors):
    choices = await adapter.related_choices(Book, "author", "", limit=20)
    assert len(choices) == 20 and isinstance(choices[0], Choice)


async def test_estimate_count_is_none_off_postgres(db, adapter):
    if not os.environ.get("DEVADMIN_TEST_DB_URL"):
        assert await adapter.estimate_count(Book) is None


@pytest.mark.postgres
async def test_estimate_count_reads_planner_rows_on_postgres(db, adapter, books):
    await Book._meta.db.execute_script('ANALYZE "book"')
    assert await adapter.estimate_count(Book) == len(books)


async def test_query_pages_with_offset(db, adapter, books):
    rows = await adapter.query(Book, _query(ordering=[Order("id", False)]), offset=2, limit=2)
    assert [r.id for r in rows] == [books[2].id, books[3].id]


async def test_each_filter_op_maps_to_its_lookup(db, adapter, books, author):
    async def titles(*filters):
        rows = await adapter.query(Book, _query(filters=filters, ordering=[Order("id", False)]), offset=0, limit=100)
        return [r.title for r in rows]

    assert await titles(Filter("title", "eq", "War and Peace")) == ["War and Peace"]
    assert await titles(Filter("title", "eq", "war and peace")) == []
    assert await titles(Filter("title", "iexact", "war AND peace")) == ["War and Peace"]
    assert await titles(Filter("title", "istartswith", "the")) == ["The Idiot"]
    assert await titles(Filter("title", "icontains", "AND")) == ["War and Peace", "Crime and Punishment"]
    assert await titles(Filter("published_on", "isnull", True)) == ["The Idiot", "Hadji Murat"]
    assert await titles(Filter("isbn", "in", ["978-0002", "978-0004"])) == ["Anna Karenina", "The Idiot"]
    assert await titles(Filter("status", "eq", "draft"), Filter("author__name", "istartswith", "leo")) == ["Hadji Murat"]


async def test_fk_filter_compares_the_stored_key(db, adapter, books, author):
    assert await adapter.count(Book, _query(filters=[Filter("author", "eq", author.id)])) == 3
    assert await adapter.count(Book, _query(filters=[Filter("author", "in", [author.id])])) == 3
    assert await adapter.count(Book, _query(filters=[Filter("publisher", "isnull", True)])) == 2


async def test_fk_filter_with_to_field_compares_the_stored_value(kinds_db, adapter):
    gadget = await Gadget.create(code="c1")
    await Gadget.create(code="c2")
    await Sticker.create(gadget=gadget)
    assert await adapter.count(Sticker, _query(filters=[Filter("gadget", "eq", "c1")])) == 1
    assert await adapter.count(Sticker, _query(filters=[Filter("gadget", "eq", "c2")])) == 0


async def test_unknown_op_is_rejected(db, adapter, books):
    with pytest.raises(ValueError):
        await adapter.query(Book, _query(filters=[Filter("title", "regex", ".*")]), offset=0, limit=10)
    with pytest.raises(ValueError):
        await adapter.count(Book, _query(search=[[Filter("title", "contains", "a")]]))


@pytest.mark.parametrize(
    "path", ["nope", "author__nope", "title__icontains", "author_id", "reviews", "author__books", "", "author__"]
)
async def test_unknown_path_segment_is_rejected(db, adapter, books, path):
    with pytest.raises(ValueError):
        await adapter.count(Book, _query(filters=[Filter(path, "eq", 1)]))
    with pytest.raises(ValueError):
        await adapter.query(Book, _query(ordering=[Order(path, False)]), offset=0, limit=10)


async def test_search_empty_and_empty_group_add_no_condition(db, adapter, books):
    assert await adapter.count(Book, _query()) == len(books)
    assert await adapter.count(Book, _query(search=[[]])) == len(books)
    assert await adapter.count(Book, _query(search=[[], [Filter("title", "icontains", "war")]])) == 1


async def test_search_group_is_or(db, adapter, books):
    group = [Filter("title", "icontains", "idiot"), Filter("title", "icontains", "anna")]
    assert await adapter.count(Book, _query(search=[group])) == 2


async def test_wildcards_match_only_literal_characters(db, adapter, author):
    await _book("100% Pure", "1", author)
    await _book("100 Pure", "2", author)
    await _book("snake_case", "3", author)
    await _book("snakeXcase", "4", author)
    await _book("back\\slash", "5", author)
    await _book("backXslash", "6", author)

    async def titles(op, value):
        rows = await adapter.query(Book, _query(search=[[Filter("title", op, value)]]), offset=0, limit=100)
        return sorted(r.title for r in rows)

    assert await titles("icontains", "%") == ["100% Pure"]
    assert await titles("icontains", "_") == ["snake_case"]
    assert await titles("icontains", "\\") == ["back\\slash"]
    assert await titles("istartswith", "100%") == ["100% Pure"]
    assert await titles("istartswith", "%") == []
    assert await titles("istartswith", "snake_") == ["snake_case"]
    assert await titles("istartswith", "_") == []


async def test_ordering_by_fk_and_by_related_field(db, adapter, books):
    by_author_name = await adapter.query(
        Book, _query(ordering=[Order("author__name", False), Order("id", False)]), offset=0, limit=100
    )
    assert [b.title for b in by_author_name][:2] == ["Crime and Punishment", "The Idiot"]
    by_author_key = await adapter.query(
        Book, _query(ordering=[Order("author", True), Order("id", False)]), offset=0, limit=100
    )
    assert [b.author_id for b in by_author_key] == sorted((b.author_id for b in books), reverse=True)


async def test_joins_load_relations_in_the_same_query(db, adapter, books, count_queries):
    with count_queries() as counter:
        rows = await adapter.query(Book, _query(joins=["author", "publisher"]), offset=0, limit=100)
        names = [r.author.name for r in rows]
    assert counter.count == 1
    assert "Leo Tolstoy" in names


async def test_nested_join(db, adapter, books, count_queries):
    await Review.create(body="great", rating=5, book=books[0])
    with count_queries() as counter:
        rows = await adapter.query(Review, _query(joins=["book__author"]), offset=0, limit=10)
        assert rows[0].book.author.name == "Leo Tolstoy"
    assert counter.count == 1


@pytest.mark.parametrize("join", ["tags", "title", "nope", "book__nope", "author__name"])
async def test_join_must_be_an_fk_path(db, adapter, books, join):
    with pytest.raises(ValueError):
        await adapter.query(Book, _query(joins=[join]), offset=0, limit=10)


async def test_to_many_path_returns_each_row_once(db, adapter, books):
    by_filter = _query(filters=[Filter("tags__name", "in", ["classic", "russian"])])
    rows = await adapter.query(Book, by_filter, offset=0, limit=100)
    assert sorted(r.title for r in rows) == ["Crime and Punishment", "War and Peace"]
    assert await adapter.count(Book, by_filter) == len(rows)

    by_search = _query(search=[[Filter("tags__name", "icontains", "s")]])
    rows = await adapter.query(Book, by_search, offset=0, limit=100)
    assert [r.title for r in rows].count("War and Peace") == 1
    assert await adapter.count(Book, by_search) == len(rows)


async def test_to_many_filter_with_unjoined_to_one_ordering(db, adapter, books):
    q = _query(
        filters=[Filter("tags__name", "in", ["classic", "russian"])],
        ordering=[Order("author__name", True), Order("id", False)],
    )
    rows = await adapter.query(Book, q, offset=0, limit=100)
    assert [r.title for r in rows] == ["War and Peace", "Crime and Punishment"]
    assert await adapter.count(Book, q) == len(rows)


async def test_to_many_search_with_joins_and_paging(db, adapter, books):
    q = _query(
        search=[[Filter("tags__name", "icontains", "s")]],
        ordering=[Order("publisher__name", False), Order("id", True)],
        joins=["author"],
    )
    rows = await adapter.query(Book, q, offset=0, limit=1)
    assert [r.title for r in rows] == ["Crime and Punishment"]
    assert rows[0].author.name == "Fyodor Dostoevsky"
    everything = await adapter.query(Book, q, offset=0, limit=100)
    assert [r.title for r in everything] == ["Crime and Punishment", "War and Peace"]
    assert await adapter.count(Book, q) == len(everything)


@pytest.mark.parametrize("path", ["tags", "tags__name", "author__books"])
async def test_to_many_ordering_is_rejected(db, adapter, books, path):
    with pytest.raises(ValueError):
        await adapter.query(Book, _query(ordering=[Order(path, False)]), offset=0, limit=100)


async def test_to_many_path_in_review_ordering_is_rejected(db, adapter, books):
    with pytest.raises(ValueError):
        await adapter.query(Review, _query(ordering=[Order("book__tags__name", False)]), offset=0, limit=100)


async def test_filter_on_m2m_field_itself(db, adapter, books):
    russian = await Tag.get(name="russian")
    assert await adapter.count(Book, _query(filters=[Filter("tags", "eq", russian.id)])) == 1


async def test_count_ignores_ordering_and_joins(db, adapter, books):
    plain = _query(filters=[Filter("status", "eq", "published")])
    decorated = _query(
        filters=[Filter("status", "eq", "published")], ordering=[Order("title", True)], joins=["author"]
    )
    assert await adapter.count(Book, plain) == await adapter.count(Book, decorated) == 3


async def test_get_returns_none_for_missing(db, adapter, books):
    assert (await adapter.get(Book, books[1].id)).title == "Anna Karenina"
    assert await adapter.get(Book, 99999) is None


async def test_get_and_create_on_a_model_keyed_by_one_to_one(kinds_db, adapter):
    gadget = await Gadget.create(code="g1")
    profile = await adapter.create(Profile, {"gadget": gadget.id, "note": "hello"})
    assert profile.gadget_id == gadget.id
    assert (await adapter.get(Profile, gadget.id)).note == "hello"
    assert await adapter.get(Profile, uuid.uuid4()) is None


async def test_create_writes_fk_to_its_column(kinds_db, adapter):
    gadget = await Gadget.create(code="c1")
    sticker = await adapter.create(Sticker, {"gadget": "c1"})
    assert sticker.gadget_id == "c1"
    assert (await Sticker.get(id=sticker.id).prefetch_related("gadget")).gadget.id == gadget.id


async def test_create_and_update_accept_null_fk(db, adapter, author):
    publisher = await Publisher.create(name="Penguin")
    book = await adapter.create(
        Book,
        {"title": "N", "isbn": "9", "price": Decimal("1"), "status": "draft", "author": author.id, "publisher": publisher.id},
    )
    assert book.publisher_id == publisher.id
    await adapter.update(book, {"publisher": None})
    assert (await Book.get(id=book.id)).publisher_id is None


async def test_create_and_update_call_save(db, adapter, author, monkeypatch):
    calls = []
    original = Book.save

    async def save(self, *args, **kwargs):
        calls.append(self.title)
        await original(self, *args, **kwargs)

    monkeypatch.setattr(Book, "save", save)
    book = await adapter.create(Book, {"title": "N", "isbn": "9", "price": Decimal("1"), "status": "draft", "author": author.id})
    await adapter.update(book, {"title": "M"})
    assert calls == ["N", "M"]


@pytest.mark.parametrize("key", ["nope", "author_id", "tags", "reviews", "id"])
async def test_create_rejects_keys_that_are_not_writable_columns(db, adapter, author, key):
    data = {"title": "N", "isbn": "9", "price": Decimal("1"), "status": "draft", "author": author.id, key: 1}
    with pytest.raises(ValueError):
        await adapter.create(Book, data)
    assert await Book.all().count() == 0


@pytest.mark.parametrize("key", ["nope", "author_id", "tags", "reviews", "id"])
async def test_update_rejects_keys_that_are_not_writable_columns(db, adapter, books, key):
    book = books[0]
    with pytest.raises(ValueError):
        await adapter.update(book, {"title": "Changed", key: 1})
    assert book.title == "War and Peace"
    assert (await Book.get(id=book.id)).title == "War and Peace"


async def test_atomic_rolls_back_on_error(db, adapter, author):
    with pytest.raises(RuntimeError):
        async with adapter.atomic():
            book = await adapter.create(
                Book, {"title": "Ghost", "isbn": "9", "price": Decimal("1"), "status": "draft", "author": author.id}
            )
            await adapter.update(author, {"name": "Changed"})
            raise RuntimeError("boom")
    assert await adapter.get(Book, book.id) is None
    assert (await Author.get(id=author.id)).name == "Leo Tolstoy"


async def test_related_choices_orders_by_key_and_matches_key(db, adapter, many_authors):
    choices = await adapter.related_choices(Book, "author", "", limit=20)
    assert [c.pk for c in choices] == [a.id for a in many_authors[:20]]
    assert choices[0] == Choice(pk=many_authors[0].id, label="Author 01")
    target = many_authors[4]
    assert await adapter.related_choices(Book, "author", str(target.id), limit=20) == [
        Choice(pk=target.id, label=target.name)
    ]
    assert await adapter.related_choices(Book, "author", "Author", limit=20) == []


async def test_related_choices_searches_unique_strings_and_returns_the_stored_value(kinds_db, adapter):
    await Gadget.create(code="ab1")
    await Gadget.create(code="AB2")
    await Gadget.create(code="zz")
    await Gadget.create(code="x%b")
    choices = await adapter.related_choices(Sticker, "gadget", "ab", limit=20)
    assert sorted(c.pk for c in choices) == ["AB2", "ab1"]
    assert {c.label for c in choices} == {"ab1", "AB2"}
    assert await adapter.related_choices(Sticker, "gadget", "%", limit=20) == []
    assert len(await adapter.related_choices(Sticker, "gadget", "ab", limit=1)) == 1


@pytest.mark.parametrize("field", ["tags", "title", "nope", "author_id"])
async def test_related_choices_needs_an_fk_field(db, adapter, field):
    with pytest.raises(ValueError):
        await adapter.related_choices(Book, field, "", limit=20)


async def test_fk_reprs_one_query_per_target(db, adapter, books, count_queries):
    with count_queries() as counter:
        reprs = await adapter.fk_reprs(books[0])
    assert reprs == {"author": "Leo Tolstoy", "publisher": "Penguin"}
    assert counter.count == 2
    with count_queries() as counter:
        reprs = await adapter.fk_reprs(books[1])
    assert reprs == {"author": "Leo Tolstoy"}
    assert counter.count == 1


async def test_fk_reprs_without_keys_runs_no_query(db, adapter, count_queries):
    review = await Review.create(body="orphan", rating=1, book=None)
    with count_queries() as counter:
        assert await adapter.fk_reprs(review) == {}
    assert counter.count == 0


async def test_fk_reprs_skips_missing_targets(db, adapter, books):
    publisher = await Publisher.get(name="Penguin")
    dangling = Book(title="X", isbn="X", price=Decimal("1"), status=Status.draft, author_id=99999, publisher_id=publisher.id)
    assert await adapter.fk_reprs(dangling) == {"publisher": "Penguin"}


async def test_fk_reprs_uses_the_to_field(kinds_db, adapter):
    gadget = await Gadget.create(code="c1")
    sticker = await Sticker.create(gadget=gadget)
    assert await adapter.fk_reprs(sticker) == {"gadget": "c1"}
    assert await adapter.fk_reprs(Sticker(gadget_id="c2")) == {}


async def test_count_queries_counts_and_restores(db, count_queries):
    with count_queries() as counter:
        await Author.create(name="A")
        await Author.all().count()
    assert counter.count == 2
    await Author.all().count()
    assert counter.count == 2


async def test_update_rejects_a_uuid_primary_key(kinds_db, adapter):
    first = await Gadget.create(code="g1", count=1)
    second = await Gadget.create(code="g2", count=2)
    first_id = first.id
    with pytest.raises(ValueError):
        await adapter.update(first, {"id": second.id, "code": "g1-edited", "count": 99})
    with pytest.raises(ValueError):
        await adapter.update(first, {"id": uuid.uuid4(), "count": 7})
    with pytest.raises(ValueError):
        await adapter.update(first, {"id": first_id})
    assert (first.id, first.code, first.count) == (first_id, "g1", 1)
    rows = await Gadget.all().order_by("code")
    assert [(g.id, g.code, g.count) for g in rows] == [(first_id, "g1", 1), (second.id, "g2", 2)]


async def test_update_rejects_a_character_primary_key(kinds_db, adapter):
    first = await CharKey.create(code="A")
    await CharKey.create(code="B")
    with pytest.raises(ValueError):
        await adapter.update(first, {"code": "C"})
    with pytest.raises(ValueError):
        await adapter.update(first, {"code": "B"})
    assert first.code == "A"
    assert [k.code for k in await CharKey.all().order_by("code")] == ["A", "B"]


async def test_update_rejects_a_one_to_one_primary_key(kinds_db, adapter):
    gadget = await Gadget.create(code="g1")
    other = await Gadget.create(code="g2")
    profile = await Profile.create(gadget=gadget, note="n")
    with pytest.raises(ValueError):
        await adapter.update(profile, {"gadget": other.id, "note": "changed"})
    assert (profile.gadget_id, profile.note) == (gadget.id, "n")
    assert [(p.gadget_id, p.note) for p in await Profile.all()] == [(gadget.id, "n")]


async def test_create_accepts_a_natural_primary_key(kinds_db, adapter):
    key = uuid.uuid4()
    gadget = await adapter.create(Gadget, {"id": key, "code": "g1"})
    assert gadget.id == key and (await adapter.get(Gadget, key)).code == "g1"
    char_key = await adapter.create(CharKey, {"code": "K9"})
    assert char_key.code == "K9" and await adapter.get(CharKey, "K9") is not None


async def test_update_forgets_the_cached_related_object(db, adapter, books):
    review = await Review.create(body="b", rating=1, book=books[0])
    loaded = await Review.get(id=review.id).select_related("book")
    assert loaded.book.title == "War and Peace"
    await adapter.update(loaded, {"book": books[1].id})
    assert "_book" not in vars(loaded)
    assert (await loaded.book).title == "Anna Karenina"
    await loaded.fetch_related("book")
    assert loaded.book.title == "Anna Karenina"
    await adapter.update(loaded, {"book": None})
    assert await loaded.book is None


async def test_fk_reprs_one_query_for_two_fks_to_the_same_model(kinds_db, adapter, count_queries):
    first = await Gadget.create(code="a")
    second = await Gadget.create(code="b")
    pairing = await Pairing.create(left=first, right=second)
    with count_queries() as counter:
        reprs = await adapter.fk_reprs(pairing)
    assert counter.count == 1
    assert reprs == {"left": "a", "right": "b"}
    same = await Pairing.create(left=first, right=first)
    with count_queries() as counter:
        reprs = await adapter.fk_reprs(same)
    assert counter.count == 1
    assert reprs == {"left": "a", "right": "a"}


async def test_count_queries_restores_when_the_block_raises(db, count_queries):
    client_class = type(Author._meta.db)
    original = vars(client_class)["execute_query"]
    with pytest.raises(RuntimeError):
        with count_queries() as counter:
            await Author.all().count()
            raise RuntimeError("boom")
    assert vars(client_class)["execute_query"] is original
    await Author.all().count()
    assert counter.count == 1


async def test_two_hop_fk_path(db, adapter, books, author):
    tolstoy_review = await Review.create(body="a", rating=5, book=books[0])
    dostoevsky_review = await Review.create(body="b", rating=4, book=books[2])
    orphan = await Review.create(body="c", rating=3, book=None)

    async def ids(*filters, ordering=(Order("id", False),)):
        rows = await adapter.query(Review, _query(filters=filters, ordering=ordering), offset=0, limit=100)
        return [r.id for r in rows]

    assert await ids(Filter("book__author", "eq", author.id)) == [tolstoy_review.id]
    assert await ids(Filter("book__author", "in", [author.id, books[2].author_id])) == [
        tolstoy_review.id,
        dostoevsky_review.id,
    ]
    assert await ids(Filter("book__author", "isnull", True)) == [orphan.id]
    linked = Filter("book__author", "isnull", False)
    assert await ids(linked, ordering=[Order("book__author", True)]) == [dostoevsky_review.id, tolstoy_review.id]
    assert await ids(linked, ordering=[Order("book__author__name", False)]) == [
        dostoevsky_review.id,
        tolstoy_review.id,
    ]


async def test_fk_with_custom_source_field(kinds_db, adapter):
    first_owner = await CharKey.create(code="K1")
    second_owner = await CharKey.create(code="K2")
    spare_owner = await CharKey.create(code="K3")
    first = await Gadget.create(code="a", owner=first_owner)
    second = await Gadget.create(code="b", owner=second_owner)
    unowned = await Gadget.create(code="c")

    async def codes(*filters, ordering=(Order("code", False),)):
        rows = await adapter.query(Gadget, _query(filters=filters, ordering=ordering), offset=0, limit=100)
        return [g.code for g in rows]

    assert await codes(Filter("owner", "eq", "K1")) == ["a"]
    assert await codes(Filter("owner", "in", ["K1", "K2"])) == ["a", "b"]
    assert await codes(Filter("owner", "isnull", True)) == [unowned.code]
    assert await codes(Filter("owner", "isnull", False), ordering=[Order("owner", True)]) == ["b", "a"]
    created = await adapter.create(Gadget, {"code": "d", "owner": spare_owner.code})
    assert created.owner_id == "K3"
    assert (await Gadget.get(code="d")).owner_id == "K3"
    assert await adapter.fk_reprs(first) == {"owner": "K1"}
    assert await adapter.fk_reprs(second) == {"owner": "K2"}


@pytest.mark.postgres
async def test_update_a_model_keyed_by_one_to_one(kinds_db, adapter):
    gadget = await Gadget.create(code="g1")
    profile = await Profile.create(gadget=gadget, note="a")
    await adapter.update(profile, {"note": "b"})
    assert (await adapter.get(Profile, gadget.id)).note == "b"


JSON_VALUES = [{"a": [1, None], "b": "x"}, [1, "x", {"y": False}], 7, 1.5, True, False, None, "hello", "123", "true", "null", ""]


def _same_json(actual, expected) -> bool:
    return actual == expected and type(actual) is type(expected)


@pytest.mark.parametrize("value", JSON_VALUES, ids=repr)
async def test_create_stores_every_json_kind(db, adapter, author, value):
    book = await adapter.create(
        Book, {"title": "J", "isbn": "J1", "price": Decimal("1"), "status": "draft", "author": author.id, "meta": value}
    )
    assert _same_json(book.meta, value)
    assert _same_json(adapter.to_dict(book)["meta"], value)
    fresh = await adapter.get(Book, book.id)
    assert _same_json(fresh.meta, value)
    assert _same_json(adapter.to_dict(fresh)["meta"], value)


@pytest.mark.parametrize("value", JSON_VALUES, ids=repr)
async def test_update_stores_every_json_kind(db, adapter, author, value):
    book = await _book("J", "J1", author, meta={"before": 1})
    returned = await adapter.update(book, {"meta": value, "title": "K"})
    assert returned is book
    assert _same_json(book.meta, value)
    assert _same_json(adapter.to_dict(book)["meta"], value)
    fresh = await adapter.get(Book, book.id)
    assert _same_json(fresh.meta, value)
    assert fresh.title == "K"
    assert _same_json(adapter.to_dict(fresh)["meta"], value)


async def test_update_with_no_data_is_a_no_op_without_queries(kinds_db, adapter, author, count_queries):
    char_key = await CharKey.create(code="A")
    book = await _book("T", "1", author)
    with count_queries() as counter:
        assert await adapter.update(char_key, {}) is char_key
        assert await adapter.update(book, {}) is book
    assert counter.count == 0
    assert char_key.code == "A" and book.title == "T"
    assert [k.code for k in await CharKey.all()] == ["A"]


async def _fresh_document(adapter, pk) -> Document:
    return await adapter.get(Document, pk)


@pytest.mark.parametrize("stored", ["123", "hello"])
async def test_update_keeps_json_strings_in_fields_not_named(kinds_db, adapter, stored):
    created = await adapter.create(Document, {"title": "a", "meta": stored, "extra": "true"})
    fresh = await _fresh_document(adapter, created.id)
    assert _same_json(fresh.meta, stored) and _same_json(fresh.extra, "true")

    await adapter.update(fresh, {"title": "K"})
    assert _same_json(fresh.meta, stored) and _same_json(fresh.extra, "true")
    again = await _fresh_document(adapter, created.id)
    assert again.title == "K"
    assert _same_json(again.meta, stored) and _same_json(again.extra, "true")

    await adapter.update(again, {"meta": {"a": 1}})
    assert _same_json(again.meta, {"a": 1}) and _same_json(again.extra, "true")
    third = await _fresh_document(adapter, created.id)
    assert _same_json(third.meta, {"a": 1}) and _same_json(third.extra, "true")


@pytest.mark.parametrize("stored", ["123", "hello"])
async def test_failed_update_leaves_the_python_strings_on_the_instance(kinds_db, adapter, stored):
    await adapter.create(Document, {"title": "taken"})
    created = await adapter.create(Document, {"title": "a", "meta": stored, "extra": "true"})
    fresh = await _fresh_document(adapter, created.id)
    with pytest.raises(IntegrityError):
        await adapter.update(fresh, {"title": "taken"})
    assert _same_json(fresh.meta, stored) and _same_json(fresh.extra, "true")
    again = await _fresh_document(adapter, created.id)
    assert again.title == "a"
    assert _same_json(again.meta, stored) and _same_json(again.extra, "true")


async def test_create_keeps_tortoise_meaning_of_a_string_default(kinds_db, adapter):
    await Document.create(title="plain")
    plain = await Document.get(title="plain")
    assert _same_json(plain.settings, {})

    created = await adapter.create(Document, {"title": "a"})
    assert _same_json(created.settings, {})
    assert _same_json(adapter.to_dict(created)["settings"], {})
    assert _same_json((await _fresh_document(adapter, created.id)).settings, {})

    await adapter.update(created, {"title": "b"})
    assert _same_json((await _fresh_document(adapter, created.id)).settings, {})


async def test_create_stores_an_explicit_string_over_a_json_default(kinds_db, adapter):
    created = await adapter.create(Document, {"title": "a", "settings": "{}"})
    assert _same_json(created.settings, "{}")
    assert _same_json((await _fresh_document(adapter, created.id)).settings, "{}")


@pytest.fixture
def captured_updates(monkeypatch):
    statements: list[str] = []
    client_class = type(connections.get("default"))
    original = client_class.execute_query

    async def capturing(self, query, values=None):
        if query.lstrip().upper().startswith("UPDATE"):
            statements.append(query)
        return await original(self, query, values)

    monkeypatch.setattr(client_class, "execute_query", capturing)
    return statements


def _set_columns(statement: str) -> list[str]:
    assignments = statement.split(" SET ", 1)[1].rsplit(" WHERE ", 1)[0]
    return re.findall(r'"([^"]+)"=', assignments)


async def test_update_keeps_a_concurrent_change_to_another_column(db, adapter, books):
    first = await adapter.get(Book, books[0].id)
    stale = await adapter.get(Book, books[0].id)
    await adapter.update(first, {"title": "Renamed"})
    await adapter.update(stale, {"price": Decimal("99.50")})
    fresh = await adapter.get(Book, books[0].id)
    assert fresh.title == "Renamed"
    assert fresh.price == Decimal("99.50")


async def test_update_keeps_a_concurrent_change_to_another_column_of_a_uuid_keyed_row(kinds_db, adapter):
    created = await Gadget.create(code="g1", count=1)
    first = await adapter.get(Gadget, created.id)
    stale = await adapter.get(Gadget, created.id)
    await adapter.update(first, {"code": "g2"})
    await adapter.update(stale, {"count": 7})
    fresh = await adapter.get(Gadget, created.id)
    assert (fresh.code, fresh.count) == ("g2", 7)


async def test_update_writes_only_the_named_columns(db, adapter, books, captured_updates):
    book = await adapter.get(Book, books[0].id)
    await adapter.update(book, {"title": "Renamed"})
    await adapter.update(book, {"publisher": None, "meta": "text"})
    assert [_set_columns(statement) for statement in captured_updates] == [["title"], ["publisher_id", "meta"]]
    fresh = await adapter.get(Book, books[0].id)
    assert (fresh.title, fresh.publisher_id, fresh.meta) == ("Renamed", None, "text")


async def test_update_writes_an_fk_under_its_source_column(kinds_db, adapter, captured_updates):
    owner = await CharKey.create(code="K1")
    gadget = await Gadget.create(code="g1")
    await adapter.update(gadget, {"owner": owner.code})
    assert [_set_columns(statement) for statement in captured_updates] == [["owner_ref", "updated_at"]]
    assert (await adapter.get(Gadget, gadget.id)).owner_id == "K1"


async def test_update_bumps_an_auto_now_field(kinds_db, adapter, captured_updates):
    long_ago = datetime(2000, 1, 1, tzinfo=UTC)
    created = await Gadget.create(code="g1", count=1)
    await Gadget.filter(id=created.id).update(updated_at=long_ago)
    gadget = await adapter.get(Gadget, created.id)
    assert gadget.updated_at == long_ago
    await adapter.update(gadget, {"count": 2})
    assert _set_columns(captured_updates[-1]) == ["count", "updated_at"]
    fresh = await adapter.get(Gadget, created.id)
    assert fresh.count == 2
    assert fresh.updated_at > long_ago
    assert fresh.created_at == created.created_at


@pytest.fixture
def no_listeners(monkeypatch):
    from tortoise.models import Model
    from tortoise.signals import Signals

    monkeypatch.setattr(Model, "_listeners", {signal: {} for signal in Signals})


async def test_a_post_save_listener_keeps_the_named_columns_only(db, adapter, books, no_listeners, captured_updates):
    from tortoise.signals import post_save

    seen = []

    async def after(sender, instance, created, using_db, update_fields):
        seen.append(list(update_fields))

    post_save(Book)(after)
    book = await adapter.get(Book, books[0].id)
    assert await adapter.update(book, {"title": "Renamed", "author": books[2].author_id}) is book
    assert seen == [["title", "author_id"]]
    assert [_set_columns(statement) for statement in captured_updates] == [["title", "author_id"]]


async def test_a_pre_save_listener_makes_update_save_the_whole_row(db, adapter, books, no_listeners, captured_updates):
    from tortoise.signals import pre_save

    seen = []

    async def before(sender, instance, using_db, update_fields):
        seen.append(update_fields)
        instance.isbn = "derived-" + instance.title

    pre_save(Book)(before)
    book = await adapter.get(Book, books[0].id)
    assert await adapter.update(book, {"title": "Renamed"}) is book
    assert seen == [None]
    assert len(_set_columns(captured_updates[-1])) == len(Book._meta.fields_db_projection) - 1
    fresh = await adapter.get(Book, books[0].id)
    assert (fresh.title, fresh.isbn) == ("Renamed", "derived-Renamed")


async def test_a_save_override_makes_update_save_the_whole_row(kinds_db, adapter, captured_updates):
    from tests.app.kinds import Slot

    created = await adapter.create(Slot, {"code": "A1"})
    assert (await adapter.get(Slot, created.id)).full_code == "SLOT-A1"
    slot = await adapter.get(Slot, created.id)
    assert await adapter.update(slot, {"code": "B2"}) is slot
    assert slot.full_code == "SLOT-B2"
    assert _set_columns(captured_updates[-1]) == ["code", "full_code", "meta", "extra"]
    fresh = await adapter.get(Slot, created.id)
    assert (fresh.code, fresh.full_code) == ("B2", "SLOT-B2")


async def test_a_save_override_in_an_abstract_base_makes_update_save_the_whole_row(kinds_db, adapter, captured_updates):
    from tests.app.kinds import Badge

    created = await adapter.create(Badge, {"name": "gold"})
    badge = await adapter.get(Badge, created.id)
    await adapter.update(badge, {"name": "silver"})
    assert _set_columns(captured_updates[-1]) == ["name", "label"]
    fresh = await adapter.get(Badge, created.id)
    assert (fresh.name, fresh.label) == ("silver", "SILVER")


@pytest.mark.parametrize("stored", ["123", "hello"])
async def test_the_whole_row_save_keeps_json_strings(kinds_db, adapter, stored):
    from tests.app.kinds import Slot

    created = await adapter.create(Slot, {"code": "A1", "meta": stored, "extra": "true"})
    fresh = await adapter.get(Slot, created.id)
    assert _same_json(fresh.meta, stored) and _same_json(fresh.extra, "true")
    await adapter.update(fresh, {"code": "B2"})
    assert _same_json(fresh.meta, stored) and _same_json(fresh.extra, "true")
    again = await adapter.get(Slot, created.id)
    assert (again.code, again.full_code) == ("B2", "SLOT-B2")
    assert _same_json(again.meta, stored) and _same_json(again.extra, "true")
    await adapter.update(again, {"meta": "null"})
    third = await adapter.get(Slot, created.id)
    assert _same_json(third.meta, "null") and _same_json(third.extra, "true")


async def test_which_models_are_saved_whole(kinds_db, no_listeners):
    from tortoise.signals import post_save, pre_save

    from devadmin.adapters.tortoise.queries import _saves_other_columns
    from tests.app.kinds import Badge, Slot

    async def listener(*args):
        return None

    assert not _saves_other_columns(Book) and not _saves_other_columns(Document) and not _saves_other_columns(Gadget)
    assert _saves_other_columns(Slot) and _saves_other_columns(Badge)
    post_save(Book)(listener)
    assert not _saves_other_columns(Book)
    pre_save(Author)(listener)
    assert _saves_other_columns(Author) and not _saves_other_columns(Book)


async def test_update_runs_the_validators_of_the_written_fields_only(db, adapter, books, monkeypatch):
    from tortoise.exceptions import ValidationError
    from tortoise.validators import MinLengthValidator

    book = await adapter.get(Book, books[0].id)
    monkeypatch.setattr(Book._meta.fields_map["isbn"], "validators", [MinLengthValidator(50)])
    await adapter.update(book, {"title": "Renamed"})
    with pytest.raises(ValidationError):
        await adapter.update(book, {"isbn": "short"})
    assert (await Book.get(id=book.id)).isbn == books[0].isbn


def _new_book(author_id, **extra):
    return {"title": "N", "isbn": "N1", "price": Decimal("1"), "status": "draft", "author": author_id, **extra}


async def test_a_unique_violation_is_a_write_error(db, adapter, books):
    with pytest.raises(adapter.write_errors):
        await adapter.create(Book, _new_book(books[0].author_id, isbn=books[1].isbn))
    with pytest.raises(adapter.write_errors):
        await adapter.update(await adapter.get(Book, books[0].id), {"isbn": books[1].isbn})


async def test_a_foreign_key_violation_is_a_write_error(db, adapter, books):
    with pytest.raises(adapter.write_errors):
        await adapter.create(Book, _new_book(99999))
    with pytest.raises(adapter.write_errors):
        await adapter.update(await adapter.get(Book, books[0].id), {"author": 99999})
    assert (await adapter.get(Book, books[0].id)).author_id == books[0].author_id


async def test_a_missing_required_value_is_a_write_error(db, adapter, books):
    with pytest.raises(adapter.write_errors):
        await adapter.create(Book, _new_book(books[0].author_id, title=None))
    with pytest.raises(adapter.write_errors):
        await adapter.update(await adapter.get(Book, books[0].id), {"title": None})
    assert (await adapter.get(Book, books[0].id)).title == "War and Peace"


async def test_an_over_long_string_is_a_write_error(db, adapter, books):
    with pytest.raises(adapter.write_errors):
        await adapter.create(Book, _new_book(books[0].author_id, title="x" * 256))
    with pytest.raises(adapter.write_errors):
        await adapter.update(await adapter.get(Book, books[0].id), {"title": "x" * 256})


async def test_a_validator_failure_is_a_write_error(db, adapter, books, monkeypatch):
    from tortoise.validators import RegexValidator

    monkeypatch.setattr(Book._meta.fields_map["isbn"], "validators", [RegexValidator("^[0-9-]+$", 0)])
    with pytest.raises(adapter.write_errors):
        await adapter.create(Book, _new_book(books[0].author_id, isbn="abc"))
    with pytest.raises(adapter.write_errors):
        await adapter.update(await adapter.get(Book, books[0].id), {"isbn": "abc"})


def test_programming_errors_are_not_write_errors(adapter):
    from tortoise.exceptions import OperationalError

    for error in (AttributeError, TypeError, NameError, KeyError, RuntimeError, OperationalError, ValueError):
        assert not issubclass(error, adapter.write_errors)


def test_write_errors_are_exactly_the_data_rejections(adapter):
    from tortoise.exceptions import FieldError, IntegrityError, ValidationError

    from devadmin.adapters.base import RejectedValue

    assert adapter.write_errors == (IntegrityError, ValidationError, FieldError, RejectedValue)
    assert issubclass(RejectedValue, ValueError)


async def test_a_required_value_set_to_none_is_rejected_before_saving(db, adapter, books, count_queries):
    from devadmin.adapters.base import RejectedValue

    book = await adapter.get(Book, books[0].id)
    with count_queries() as counter:
        with pytest.raises(RejectedValue, match="^Title is required$"):
            await adapter.create(Book, _new_book(books[0].author_id, title=None))
        with pytest.raises(RejectedValue, match="^Author is required$"):
            await adapter.update(book, {"author": None})
        with pytest.raises(RejectedValue, match="^Price is required$"):
            await adapter.update(book, {"title": "Fine", "price": None})
    assert counter.count == 0
    assert book.author_id == books[0].author_id and book.title == "War and Peace"
    assert (await adapter.get(Book, books[0].id)).title == "War and Peace"
    updated = await adapter.update(book, {"publisher": None})
    assert updated.publisher_id is None


@pytest.mark.parametrize("data", [{"nope": 1}, {"id": 5}, {"author_id": 1}, {"title": None, "nope": 1}])
async def test_argument_errors_stay_plain_value_errors(db, adapter, books, data):
    book = await adapter.get(Book, books[0].id)
    with pytest.raises(ValueError) as caught:
        await adapter.update(book, data)
    assert not isinstance(caught.value, adapter.write_errors)


async def test_a_value_error_raised_by_host_save_code_is_not_a_write_error(kinds_db, adapter, monkeypatch):
    from tests.app.kinds import Slot

    slot = await adapter.create(Slot, {"code": "A1"})

    async def failing(self, *args, **kwargs):
        raise ValueError("host bug")

    monkeypatch.setattr(Slot, "save", failing)
    with pytest.raises(ValueError, match="host bug") as caught:
        await adapter.update(slot, {"code": "B2"})
    assert not isinstance(caught.value, adapter.write_errors)


async def test_rejection_message_is_the_first_line_of_the_database_message(db, adapter, books):
    with pytest.raises(adapter.write_errors) as caught:
        await adapter.create(Book, _new_book(books[0].author_id, isbn=books[1].isbn))
    message = adapter.rejection_message(caught.value)
    assert message and "\n" not in message and len(message) <= 200
    assert "INSERT" not in message.upper()
    assert "isbn" in message.lower() or "unique" in message.lower()


def test_rejection_message_is_one_short_line(adapter):
    from tortoise.exceptions import IntegrityError, ValidationError

    assert adapter.rejection_message(IntegrityError("first line\nUPDATE x SET y=1")) == "first line"
    assert adapter.rejection_message(ValidationError("  " + "y" * 500)) == "y" * 200
    assert adapter.rejection_message(IntegrityError("")) == "IntegrityError"
    assert adapter.rejection_message(IntegrityError("\n\n  \nsecond")) == "second"


@pytest.mark.parametrize(
    "flt",
    [
        Filter("isbn", "eq", "x-secret"),
        Filter("isbn", "in", ["978-0001", "x-secret"]),
        Filter("price", "eq", Decimal("1.25")),
        Filter("author", "eq", 3),
    ],
    ids=["eq", "in", "decimal", "fk"],
)
async def test_a_filter_value_rejected_by_a_host_validator_is_a_value_error(db, adapter, books, monkeypatch, flt):
    from tortoise.validators import MinValueValidator, RegexValidator

    from devadmin.adapters.base import RejectedValue

    monkeypatch.setattr(Book._meta.fields_map["isbn"], "validators", [RegexValidator("^[0-9-]+$", 0)])
    monkeypatch.setattr(Book._meta.fields_map["price"], "validators", [MinValueValidator(Decimal("2"))])
    monkeypatch.setattr(Book._meta.fields_map["author_id"], "validators", [MinValueValidator(1000)])
    for run in (
        lambda q: adapter.query(Book, q, 0, 10),
        lambda q: adapter.count(Book, q),
        lambda q: adapter.query_keys(Book, q, 10),
    ):
        for q in (_query(filters=[flt]), _query(search=[[Filter("title", "icontains", "a"), flt]])):
            with pytest.raises(RejectedValue) as caught:
                await run(q)
            assert "secret" not in str(caught.value) and "1.25" not in str(caught.value)
            assert caught.value.__cause__ is None


async def test_a_filter_value_accepted_by_a_host_validator_still_filters(db, adapter, books, monkeypatch):
    from tortoise.validators import RegexValidator

    monkeypatch.setattr(Book._meta.fields_map["isbn"], "validators", [RegexValidator("^[0-9-]+$", 0)])
    q = _query(filters=[Filter("isbn", "eq", "978-0001")])
    assert [b.title for b in await adapter.query(Book, q, 0, 10)] == ["War and Peace"]
    assert await adapter.count(Book, q) == 1


class _NotAMapping:
    def get(self, key, default=None):
        return {}


async def test_an_unexpected_listener_structure_takes_the_whole_row_path(db, adapter, books, monkeypatch, captured_updates):
    from tortoise.models import Model

    from devadmin.adapters.tortoise.queries import _saves_other_columns

    monkeypatch.setattr(Model, "_listeners", _NotAMapping())
    assert _saves_other_columns(Book)
    book = await adapter.get(Book, books[0].id)
    await adapter.update(book, {"title": "Renamed"})
    assert len(_set_columns(captured_updates[-1])) == len(Book._meta.fields_db_projection) - 1
    assert (await adapter.get(Book, books[0].id)).title == "Renamed"


def test_a_missing_listener_registry_means_a_whole_row_save(monkeypatch):
    from tortoise.models import Model
    from tortoise.signals import Signals

    from devadmin.adapters.tortoise.queries import _saves_other_columns

    monkeypatch.delattr(Model, "_listeners")
    assert _saves_other_columns(Book)
    monkeypatch.setattr(Model, "_listeners", {Signals.pre_save: None}, raising=False)
    assert _saves_other_columns(Book)


async def test_a_decimal_too_wide_for_tortoise_is_a_rejected_value(kinds_db, adapter):
    from devadmin.adapters.base import RejectedValue
    from tests.app.kinds import Wide

    with pytest.raises(RejectedValue, match="^Whole is out of range$") as caught:
        await adapter.create(Wide, {"whole": Decimal("9" * 30)})
    assert caught.value.__cause__ is None and await Wide.all().count() == 0
    wide = await adapter.create(Wide, {"whole": Decimal("12")})
    with pytest.raises(RejectedValue, match="^Fine is out of range$"):
        await adapter.update(wide, {"fine": Decimal("1" * 38 + ".25")})
    assert wide.fine is None and (await Wide.get(id=wide.id)).fine is None
    assert (await adapter.update(wide, {"fine": Decimal("1.25")})).fine == Decimal("1.25")


@pytest.mark.parametrize("error", ["InvalidOperation", "DivisionByZero"])
async def test_a_decimal_error_raised_by_host_save_code_propagates(kinds_db, adapter, monkeypatch, error):
    import decimal

    from tests.app.kinds import Wide

    wide = await adapter.create(Wide, {"whole": Decimal("1")})
    exception = getattr(decimal, error)

    async def failing_save(self, *args, **kwargs):
        raise exception("host arithmetic bug")

    monkeypatch.setattr(Wide, "save", failing_save)
    with pytest.raises(exception, match="host arithmetic bug") as caught:
        await adapter.create(Wide, {"whole": Decimal("2")})
    assert not isinstance(caught.value, adapter.write_errors)
    with pytest.raises(exception, match="host arithmetic bug"):
        await adapter.update(wide, {"whole": Decimal("3")})


async def test_the_number_check_describes_nothing_unless_a_value_is_out_of_range(kinds_db, adapter, monkeypatch):
    from devadmin.adapters.tortoise import queries
    from tests.app.kinds import Wide

    calls = []
    original = queries.describe

    def spy(model):
        calls.append(model)
        return original(model)

    monkeypatch.setattr(queries, "describe", spy)
    queries._check_numbers(Author, {"name": "x", "bio": None})
    queries._check_numbers(Wide, {"whole": Decimal("12"), "fine": None})
    assert calls == []
    author = await Author.create(name="A")
    await adapter.update(author, {"name": "B"})
    assert calls == [Author]
    with pytest.raises(RejectedValue):
        queries._check_numbers(Wide, {"whole": Decimal("9" * 30)})
    assert calls == [Author, Wide]


async def test_other_arithmetic_errors_during_save_are_not_rejected_values(kinds_db, adapter, monkeypatch):
    from tests.app.kinds import Wide

    async def failing_save(self, *args, **kwargs):
        raise ZeroDivisionError()

    monkeypatch.setattr(Wide, "save", failing_save)
    with pytest.raises(ZeroDivisionError):
        await adapter.create(Wide, {"whole": Decimal("1")})


async def test_query_keys_returns_only_the_ordered_keys(db, adapter, books, count_queries):
    ordering = [Order("author__name", False), Order("id", True)]
    q = _query(filters=[Filter("status", "eq", Status.published)], ordering=ordering, joins=["author"])
    with count_queries() as counter:
        keys = await adapter.query_keys(Book, q, 10)
    assert counter.count == 1
    assert keys == [book.id for book in await adapter.query(Book, q, 0, 10)]
    assert all(type(key) is int for key in keys) and len(keys) == 3
    assert await adapter.query_keys(Book, q, 2) == keys[:2]


async def test_query_keys_through_a_to_many_search_are_unique(db, adapter, books):
    q = _query(search=[[Filter("tags__name", "icontains", "s")]], ordering=[Order("id", False)])
    keys = await adapter.query_keys(Book, q, 10)
    assert keys == sorted(set(keys)) and len(keys) == 2


async def test_query_keys_of_uuid_and_one_to_one_keys(kinds_db, adapter):
    gadget = await Gadget.create(code="k-1")
    await Profile.create(gadget=gadget, note="n")
    assert await adapter.query_keys(Gadget, _query(), 5) == [gadget.id]
    [profile] = await adapter.query(Profile, _query(), 0, 5)
    assert await adapter.query_keys(Profile, _query(), 5) == [adapter.pk_of(profile)]


async def test_restore_inserts_the_given_key_and_automatic_values(kinds_db, adapter):
    created_at = datetime(2020, 1, 2, 3, 4, 5, tzinfo=UTC)
    key = uuid.uuid4()
    gadget = await adapter.restore(Gadget, {"id": key, "code": "r", "count": 2, "created_at": created_at})
    saved = await Gadget.get(id=key)
    assert gadget.id == key and (saved.code, saved.count, saved.created_at) == ("r", 2, created_at)


async def test_restore_keeps_a_generated_key(db, adapter, author):
    restored = await adapter.restore(Author, {"id": 41, "name": "Back"})
    assert restored.id == 41 and (await Author.get(id=41)).name == "Back"
    assert (await Author.create(name="Next")).id == 42


@pytest.mark.parametrize("data, message", [
    ({"name": "No key"}, "needs its primary key"),
    ({"id": 5, "books": []}, "not a writable field"),
    ({"id": 5, "nope": 1}, "not a writable field"),
])
async def test_restore_refuses_what_it_cannot_write(db, adapter, data, message):
    with pytest.raises(ValueError, match=message):
        await adapter.restore(Author, data)
    assert not await Author.exists()


async def test_restore_checks_required_values_and_numbers(db, adapter, author):
    with pytest.raises(RejectedValue, match="Name is required"):
        await adapter.restore(Author, {"id": 5, "name": None})
    with pytest.raises(RejectedValue, match="Price is out of range"):
        await adapter.restore(Book, {"id": 5, "title": "t", "isbn": "i", "price": Decimal("1" * 40), "status": Status.draft, "author": author.id})


async def test_restore_many_inserts_rows_in_one_statement_and_moves_the_key_on(db, adapter, count_queries):
    rows = [{"id": 100 + number, "name": f"Back {number}", "bio": '"quoted"' if number else None} for number in range(50)]
    with count_queries() as counter:
        await adapter.restore_many(Author, rows)
    assert counter.count <= 3
    assert await Author.filter(id__gte=100).count() == 50 and (await Author.get(id=101)).bio == '"quoted"'
    assert (await Author.create(name="Next")).id == 150
    await adapter.restore_many(Author, [])


async def test_restore_many_saves_rows_one_by_one_when_the_model_has_its_own_save(kinds_db, adapter):
    from tests.app.kinds import Slot

    await adapter.restore_many(Slot, [{"id": 7, "code": "a", "meta": "text"}, {"id": 8, "code": "b"}])
    assert [(slot.full_code, slot.meta) for slot in await Slot.all().order_by("id")] == [("SLOT-a", "text"), ("SLOT-b", None)]


async def test_restore_many_refuses_what_restore_refuses(db, adapter):
    with pytest.raises(ValueError, match="needs its primary key"):
        await adapter.restore_many(Author, [{"id": 1, "name": "a"}, {"name": "No key"}])
    with pytest.raises(RejectedValue, match="Name is required"):
        await adapter.restore_many(Author, [{"id": 5, "name": None}])
    assert not await Author.exists()


async def test_set_many_if_writes_only_rows_still_holding_the_expected_value(db, adapter, author, count_queries):
    books = [await Book.create(title=f"b{n}", isbn=f"i{n}", price=1, status=Status.draft, author=author) for n in range(3)]
    reviews = [await Review.create(body="x", rating=1, book=None) for _ in range(4)]
    await Review.filter(id=reviews[3].id).update(book_id=books[0].id)
    values = [(reviews[0].id, books[2].id), (reviews[1].id, books[1].id), (reviews[3].id, books[2].id)]
    with count_queries() as counter:
        written = await adapter.set_many_if(Review, "book", None, values)
    assert sorted(written) == [reviews[0].id, reviews[1].id] and counter.count == 2
    assert [review.book_id for review in await Review.all().order_by("id")] == [books[2].id, books[1].id, None, books[0].id]
    assert await adapter.set_many_if(Review, "book", None, [(reviews[0].id, books[0].id)]) == []
    with pytest.raises(ValueError):
        await adapter.set_many_if(Review, "id", None, [])


async def test_fk_reprs_many_reads_each_target_once(db, adapter, author, count_queries):
    house = await Publisher.create(name="House")
    books = [
        await Book.create(title=f"b{n}", isbn=f"i{n}", price=1, status=Status.draft, author=author, publisher=house if n % 2 else None)
        for n in range(6)
    ]
    with count_queries() as counter:
        reprs = await adapter.fk_reprs_many(books)
    assert counter.count == 2
    assert reprs == [await adapter.fk_reprs(book) for book in books]
    assert await adapter.fk_reprs_many([]) == []


async def test_add_links_many_skips_existing_links(db, adapter, author, count_queries):
    tags = [await Tag.create(name=f"t{n}") for n in range(3)]
    books = [await Book.create(title=f"b{n}", isbn=f"i{n}", price=1, status=Status.draft, author=author) for n in range(2)]
    await books[0].tags.add(tags[0])
    pairs = [(books[0].id, tags[0].id), (books[0].id, tags[1].id), (books[1].id, tags[2].id), (books[1].id, tags[2].id)]
    with count_queries() as counter:
        assert await adapter.add_links_many(Book, "tags", pairs) == 2
    assert counter.count == 2
    assert sorted(await adapter.read_links(Book, "tags", [book.id for book in books], "owner", 10)) == sorted(
        [(books[0].id, tags[0].id), (books[0].id, tags[1].id), (books[1].id, tags[2].id)]
    )
    assert await adapter.add_links_many(Book, "tags", []) == 0


async def test_count_up_to_does_not_sort_by_the_model_default_ordering(db, adapter, books, monkeypatch):
    from pypika_tortoise import Order as TortoiseOrder
    monkeypatch.setattr(Book._meta, "_default_ordering", (("title", TortoiseOrder.desc),))
    seen = []
    client = type(connections.get("default"))
    original = client.execute_query_dict

    async def spy(self, query, values=None):
        seen.append(query)
        return await original(self, query, values)

    monkeypatch.setattr(client, "execute_query_dict", spy)
    count = await adapter.count_up_to(Book, _query(filters=[Filter("status", "eq", "published")]), 1000)
    assert count == await Book.filter(status="published").count()
    assert seen and all("ORDER BY" not in query.upper() for query in seen)
