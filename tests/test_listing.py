import asyncio
import dataclasses
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from devadmin import ConfigError, ModelAdmin, SimpleFilter, display
from devadmin.adapters.base import FieldType, Filter, Order, Query
from devadmin.core.listing import (
    BadRequest,
    Cell,
    ListParams,
    ListResult,
    PageInfo,
    build_query,
    display_text,
    parse_list_params,
    run_list,
)
from devadmin.core.binding import SearchEntry
from devadmin.core.site import Site
from tests.app.kinds import Chain, Gadget, Level, Pointer, Profile, Sticker
from tests.app.models import Account, Author, Book, Publisher, Review, Status

THRESHOLD = 100_000


def admin_class(**attributes) -> type[ModelAdmin]:
    return type("ListAdmin", (ModelAdmin,), attributes)


def admin_for(make_site, key: str, **attributes):
    return make_site(overrides={key: admin_class(**attributes)}).get(key)


async def listed(admin, adapter, query_string=None, request=None, threshold=THRESHOLD) -> ListResult:
    return await run_list(admin, adapter, parse_list_params(admin, query_string or {}), request, threshold)


def texts(result: ListResult) -> list[list[str]]:
    return [[cell.text for cell in row] for row in result.cells]


def bad_request(admin, params) -> str:
    with pytest.raises(BadRequest) as caught:
        parse_list_params(admin, params)
    return str(caught.value)


@pytest.fixture
async def shelf(db):
    authors = [await Author.create(name=f"Writer {number}") for number in range(1, 4)]
    houses = [await Publisher.create(name=f"House {number}") for number in range(1, 3)]
    return [
        await Book.create(
            title=f"Shelf {number:02d}",
            isbn=f"shelf-{number:02d}",
            price=Decimal("5.00"),
            status=Status.draft,
            author=authors[number % 3],
            publisher=houses[number % 2],
        )
        for number in range(1, 31)
    ]


@pytest.fixture
def kinds_site(kinds_db, make_config):
    def factory(overrides=None) -> Site:
        built = Site(make_config(), overrides=overrides)
        built.build()
        return built

    return factory


def test_unknown_parameter_is_rejected(site):
    with pytest.raises(BadRequest):
        parse_list_params(site.get("models.Book"), {"author__name": "x"})


def test_ordering_uses_column_indexes(site):
    params = parse_list_params(site.get("models.Book"), {"o": "2.-4"})
    assert params.ordering == [(2, False), (4, True)]
    with pytest.raises(BadRequest):
        parse_list_params(site.get("models.Book"), {"o": "99"})
    with pytest.raises(BadRequest):
        parse_list_params(site.get("models.Book"), {"o": "title"})


def test_search_builds_and_of_ors_with_prefixes(site_with_overrides):
    admin = site_with_overrides.get("models.Book")
    query = build_query(admin, parse_list_params(admin, {"q": 'war "and peace"'}), None)
    assert len(query.search) == 2
    assert Filter("isbn", "istartswith", "war") in query.search[0]
    assert Filter("title", "icontains", "and peace") in query.search[1]
    assert all(f.path != "id" for f in query.search[0])


def test_ordering_always_ends_with_the_primary_key(site):
    admin = site.get("models.Book")
    query = build_query(admin, parse_list_params(admin, {"o": "2"}), None)
    assert query.ordering == [Order("title", False), Order("id", True)]


async def test_list_runs_a_constant_number_of_queries(db, site_with_overrides, adapter, books, count_queries):
    admin = site_with_overrides.get("models.Book")
    with count_queries() as counter:
        result = await run_list(admin, adapter, parse_list_params(admin, {}), None, threshold=100_000)
    assert counter.count <= 3 and result.cells[0][2].text


async def test_large_tables_show_an_estimate(db, site, adapter, books, monkeypatch):
    monkeypatch.setattr(adapter, "estimate_count", AsyncMock(return_value=240_000))
    result = await run_list(site.get("models.Book"), adapter, ListParams("", 1, [], {}), None, threshold=100_000)
    assert result.page.total is None and result.page.approximate == 240_000


@pytest.mark.parametrize(
    "name",
    ["author__name", "password_hash", "author__password_hash__startswith", "status__in", "page", "Q", "x" * 200],
)
def test_every_unknown_parameter_is_rejected_by_name(site, name):
    message = bad_request(site.get("models.Book"), {name: "a"})
    assert repr(name[:50]) in message


def test_sensitive_field_cannot_be_filtered(site):
    message = bad_request(site.get("models.Account"), {"password_hash": "a"})
    assert "'password_hash'" in message


def test_quoted_values_are_bounded_in_messages(site):
    message = bad_request(site.get("models.Book"), {"status": "y" * 500})
    assert "'status'" in message and "y" * 50 in message and "y" * 51 not in message


@pytest.mark.parametrize("name", ["q", "author", "has_publisher"])
async def test_nul_characters_are_rejected(db, make_site, adapter, books, name):
    admin = admin_for(make_site, "models.Book", list_filter=["author", PublishedFilter], search_fields=["title"])
    assert repr(name) in bad_request(admin, {name: "a\x00b"})
    params = ListParams("a\x00b", 1, [], {}) if name == "q" else ListParams("", 1, [], {name: "\x00"})
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, params, None, THRESHOLD)
    assert repr(name) in str(caught.value)


@pytest.mark.parametrize("name", ["q", "author", "has_publisher", "status"])
async def test_lone_surrogates_are_rejected(db, make_site, adapter, books, name):
    admin = admin_for(make_site, "models.Book", list_filter=["author", "status", PublishedFilter], search_fields=["title"])
    assert repr(name) in bad_request(admin, {name: "a\ud800b"})
    params = ListParams("\udfff", 1, [], {}) if name == "q" else ListParams("", 1, [], {name: "\ud800"})
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, params, None, THRESHOLD)
    assert repr(name) in str(caught.value)


def test_empty_values_mean_not_given(site):
    params = parse_list_params(site.get("models.Book"), {"q": "", "p": "", "o": "", "status": ""})
    assert params == ListParams("", 1, [], {})


def test_search_is_stripped(site):
    assert parse_list_params(site.get("models.Book"), {"q": "  war  "}).search == "war"


@pytest.mark.parametrize("raw, page", [("1", 1), ("25", 25), ("101", 101), ("000003", 3)])
def test_page_is_a_positive_decimal_number(site, raw, page):
    assert parse_list_params(site.get("models.Book"), {"p": raw}).page == page


async def test_pages_are_capped_by_their_offset(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", list_per_page=10)
    assert parse_list_params(admin, {"p": "1001"}).page == 1001
    assert "'p'" in bad_request(admin, {"p": "1002"})
    assert (await listed(admin, adapter, {"p": "1001"})).rows == []
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, ListParams("", 1002, [], {}), None, THRESHOLD)
    assert "'p'" in str(caught.value)
    with pytest.raises(BadRequest):
        await run_list(admin, adapter, ListParams("", 0, [], {}), None, THRESHOLD)


@pytest.mark.parametrize("raw", ["0", "-1", "1.5", "abc", " 2", "2 ", "+2", "20002", "1000001", "1e3", "２", "9" * 5000])
def test_invalid_page_is_rejected(site, raw):
    assert "'p'" in bad_request(site.get("models.Book"), {"p": raw})


@pytest.mark.parametrize("raw", ["title", "1..2", "+1", "1.-", "-", ".", "1.", ".1", "0", "-0", "7", "99", "2.2", "2.-2", " 2", "9" * 5000])
def test_invalid_ordering_is_rejected(site, raw):
    assert "'o'" in bad_request(site.get("models.Book"), {"o": raw})


def test_unsortable_columns_cannot_be_ordered(site_with_overrides, make_site):
    assert "'o'" in bad_request(site_with_overrides.get("models.Book"), {"o": "4"})
    admin = admin_for(make_site, "models.Book", list_display=["id", "meta"])
    assert "'o'" in bad_request(admin, {"o": "-2"})


def test_bool_filter_values(site):
    admin = site.get("models.Account")
    params = parse_list_params(admin, {"is_active": "1", "is_superuser": "0"})
    assert params.filters == {"is_active": "1", "is_superuser": "0"}
    assert build_query(admin, params, None).filters == [
        Filter("is_active", "eq", True),
        Filter("is_superuser", "eq", False),
    ]
    for raw in ("true", "2", "yes", "01"):
        assert "'is_active'" in bad_request(admin, {"is_active": raw})


def test_enum_filter_values(site):
    admin = site.get("models.Book")
    query = build_query(admin, parse_list_params(admin, {"status": "published"}), None)
    assert query.filters == [Filter("status", "eq", "published")]
    assert type(query.filters[0].value) is str
    for raw in ("Published", "Status.published", "published "):
        assert "'status'" in bad_request(admin, {"status": raw})


def test_int_enum_filter_keeps_the_original_type(kinds_site):
    admin = kinds_site().get("kinds.Gadget")
    query = build_query(admin, parse_list_params(admin, {"level": "2"}), None)
    assert query.filters == [Filter("level", "eq", 2)] and type(query.filters[0].value) is int
    assert "'level'" in bad_request(admin, {"level": "high"})


async def test_enum_filter_runs(db, site, adapter, books):
    result = await listed(site.get("models.Book"), adapter, {"status": "draft"})
    assert sorted(row.title for row in result.rows) == ["Hadji Murat", "The Idiot"]


async def test_bool_filter_runs(db, site, adapter):
    await Account.create(email="a@b.uz", is_active=True)
    await Account.create(email="c@b.uz", is_active=False)
    result = await listed(site.get("models.Account"), adapter, {"is_active": "0"})
    assert [row.email for row in result.rows] == ["c@b.uz"]


async def test_fk_filter_with_a_valid_key(db, make_site, adapter, books, author):
    admin = admin_for(make_site, "models.Book", list_filter=["author", "publisher"])
    result = await listed(admin, adapter, {"author": str(author.id)})
    assert {row.author_id for row in result.rows} == {author.id} and len(result.rows) == 3


async def test_fk_filter_null_means_empty(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", list_filter=["author", "publisher"])
    result = await listed(admin, adapter, {"publisher": "null"})
    assert sorted(row.title for row in result.rows) == ["Anna Karenina", "The Idiot"]
    assert build_query(admin, parse_list_params(admin, {"publisher": "null"}), None).filters == [
        Filter("publisher", "isnull", True)
    ]


@pytest.mark.parametrize("raw", ["abc", "null", "1.5", "99999999999", "1; drop", "9" * 5000])
async def test_fk_filter_with_garbage_is_a_bad_request(db, make_site, adapter, books, raw):
    admin = admin_for(make_site, "models.Book", list_filter=["author", "publisher"])
    assert "'author'" in bad_request(admin, {"author": raw})
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, ListParams("", 1, [], {"author": raw}), None, THRESHOLD)
    assert "'author'" in str(caught.value)


async def test_fk_filter_compares_the_to_field(kinds_site, adapter):
    gadget = await Gadget.create(code="g-1")
    other = await Gadget.create(code="g-2")
    await Sticker.create(gadget=gadget)
    await Sticker.create(gadget=other)
    admin = kinds_site({"kinds.Sticker": admin_class(list_filter=["gadget"])}).get("kinds.Sticker")
    result = await listed(admin, adapter, {"gadget": "g-2"})
    assert [row.gadget_id for row in result.rows] == ["g-2"]


class PublishedFilter(SimpleFilter):
    title = "Published"
    parameter = "has_publisher"
    seen: list = []

    def lookups(self, request):
        self.seen.append(request)
        return [("yes", "Yes"), ("no", "No")]

    def filters(self, value):
        return [Filter("publisher", "isnull", value == "no")]


async def test_simple_filter_values_are_checked_against_lookups(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", list_filter=[PublishedFilter])
    params = parse_list_params(admin, {"has_publisher": "maybe"})
    request = object()
    with pytest.raises(BadRequest) as caught:
        build_query(admin, params, request)
    assert "'has_publisher'" in str(caught.value) and PublishedFilter.seen[-1] is request
    with pytest.raises(BadRequest):
        await run_list(admin, adapter, params, request, THRESHOLD)
    query = build_query(admin, parse_list_params(admin, {"has_publisher": "no"}), request)
    assert query.filters == [Filter("publisher", "isnull", True)]
    result = await listed(admin, adapter, {"has_publisher": "yes"}, request)
    assert len(result.rows) == 3


async def test_queryset_filters_come_first_and_always_apply(db, make_site, adapter, books, monkeypatch):
    class Restricted(ModelAdmin):
        def get_queryset_filters(self, request):
            return [Filter("status", "eq", "published")]

    admin = make_site(overrides={"models.Book": Restricted}).get("models.Book")
    query = build_query(admin, parse_list_params(admin, {"status": "draft"}), None)
    assert query.filters == [Filter("status", "eq", "published"), Filter("status", "eq", "draft")]
    monkeypatch.setattr(adapter, "estimate_count", AsyncMock(return_value=240_000))
    result = await listed(admin, adapter)
    assert result.page.total == 3 and result.page.approximate is None
    adapter.estimate_count.assert_not_awaited()


def test_hand_built_params_are_checked_again(site):
    admin = site.get("models.Book")
    for params, name in (
        (ListParams("", 1, [], {"author__name": "x"}), "'author__name'"),
        (ListParams("", 1, [], {"status": "nope"}), "'status'"),
        (ListParams("", 1, [(0, False)], {}), "'o'"),
        (ListParams("", 1, [(99, False)], {}), "'o'"),
        (ListParams("x" * 201, 1, [], {}), "'q'"),
    ):
        with pytest.raises(BadRequest) as caught:
            build_query(admin, params, None)
        assert name in str(caught.value)


def test_quoted_phrases_and_unbalanced_quotes(site_with_overrides):
    admin = site_with_overrides.get("models.Book")

    def words(text):
        return [
            next(f.value for f in group if f.path == "title")
            for group in build_query(admin, ListParams(text, 1, [], {}), None).search
        ]

    assert words('war "and peace"') == ["war", "and peace"]
    assert words('"war') == ['"war']
    assert words('a "b c') == ["a", '"b', "c"]
    assert words('"" "  " x') == ["x"]
    assert words("a\tb\nc") == ["a", "b", "c"]
    assert build_query(admin, ListParams("", 1, [], {}), None).search == []


def test_exact_search_parses_the_word_for_non_text_fields(site_with_overrides, make_site):
    admin = site_with_overrides.get("models.Book")
    group = build_query(admin, ListParams("12", 1, [], {}), None).search[0]
    assert group == [Filter("id", "eq", 12), Filter("isbn", "istartswith", "12"), Filter("title", "icontains", "12")]
    group = build_query(admin, ListParams("1" * 30, 1, [], {}), None).search[0]
    assert [f.path for f in group] == ["isbn", "title"]
    priced = admin_for(make_site, "models.Book", search_fields=["=price", "=title"])
    assert build_query(priced, ListParams("25.00", 1, [], {}), None).search == [
        [Filter("price", "eq", Decimal("25.00")), Filter("title", "iexact", "25.00")]
    ]
    for word in ("NaN", "1e5", "Infinity", "2,5"):
        assert build_query(priced, ListParams(word, 1, [], {}), None).search == [[Filter("title", "iexact", word)]]


async def test_a_word_no_search_field_can_match_gives_no_rows(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", search_fields=["=id", "=price"])
    query = build_query(admin, ListParams("war 1", 1, [], {}), None)
    assert query.search[0] == [Filter("id", "in", [])]
    result = await listed(admin, adapter, {"q": "war"})
    assert result.rows == [] and result.page.total == 0 and result.page.pages == 1
    result = await listed(admin, adapter, {"q": "25.00"})
    assert [row.title for row in result.rows] == ["War and Peace"]


async def test_exact_search_on_an_out_of_range_key_returns_no_rows(db, site_with_overrides, adapter, books):
    result = await listed(site_with_overrides.get("models.Book"), adapter, {"q": "3000000000"})
    assert result.rows == []


async def test_exact_search_on_an_out_of_range_integer_column(db, make_site, adapter):
    await Review.create(body="x", rating=3)
    admin = admin_for(make_site, "models.Review", search_fields=["=rating", "body"])
    assert (await listed(admin, adapter, {"q": "3000000000"})).rows == []
    assert build_query(admin, ListParams("2147483648", 1, [], {}), None).search == [
        [Filter("body", "icontains", "2147483648")]
    ]
    assert len((await listed(admin, adapter, {"q": "3"})).rows) == 1
    assert len((await listed(admin, adapter, {"q": "-2147483648"})).rows) == 0


async def test_exact_search_across_a_relation(db, make_site, adapter, books, author):
    admin = admin_for(make_site, "models.Book", search_fields=["=author__id"])
    result = await listed(admin, adapter, {"q": str(author.id)})
    assert len(result.rows) == 3


async def test_exact_search_on_uuid_and_fk_primary_keys(kinds_site, adapter):
    gadget = await Gadget.create(code="g-1")
    await Gadget.create(code="g-2")
    await Profile.create(gadget=gadget, note="n")
    built = kinds_site()
    result = await listed(built.get("kinds.Gadget"), adapter, {"q": str(gadget.id)})
    assert [row.code for row in result.rows] == ["g-1"]
    assert [row.code for row in (await listed(built.get("kinds.Gadget"), adapter, {"q": "g-2"})).rows] == ["g-2"]
    assert (await listed(built.get("kinds.Gadget"), adapter, {"q": "not-a-uuid"})).rows == []
    profile = built.get("kinds.Profile")
    assert [row.note for row in (await listed(profile, adapter, {"q": str(gadget.id)})).rows] == ["n"]
    assert (await listed(profile, adapter, {"q": "g-1"})).rows == []


async def test_search_wildcards_match_literally(db, site_with_overrides, adapter, author):
    for number, title in enumerate(["100% pure", "100 pure", "a_b", "axb"]):
        await Book.create(title=title, isbn=f"w-{number}", price=1, status="draft", author=author)
    admin = site_with_overrides.get("models.Book")
    assert [row.title for row in (await listed(admin, adapter, {"q": "100%"})).rows] == ["100% pure"]
    assert [row.title for row in (await listed(admin, adapter, {"q": "a_b"})).rows] == ["a_b"]


async def test_search_words_are_anded(db, site_with_overrides, adapter, books):
    admin = site_with_overrides.get("models.Book")
    result = await listed(admin, adapter, {"q": 'and "peace"'})
    assert [row.title for row in result.rows] == ["War and Peace"]


def test_default_and_explicit_ordering(site, make_site):
    book = site.get("models.Book")
    assert build_query(book, ListParams("", 1, [], {}), None).ordering == [Order("id", True)]
    assert build_query(book, ListParams("", 1, [(1, False)], {}), None).ordering == [Order("id", False)]
    assert build_query(book, ListParams("", 1, [(1, True)], {}), None).ordering == [Order("id", True)]
    assert build_query(book, ListParams("", 1, [(4, True), (2, False)], {}), None).ordering == [
        Order("price", True),
        Order("title", False),
        Order("id", True),
    ]
    by_title = admin_for(make_site, "models.Book", ordering=["title"])
    assert build_query(by_title, ListParams("", 1, [], {}), None).ordering == [Order("title", False), Order("id", True)]
    by_id = admin_for(make_site, "models.Book", ordering=["id", "-title"])
    assert build_query(by_id, ListParams("", 1, [], {}), None).ordering == [Order("id", False), Order("title", True)]
    assert build_query(by_id, ListParams("", 1, [(2, False)], {}), None).ordering == [
        Order("title", False),
        Order("id", True),
    ]


def test_method_column_orders_by_its_declared_path(make_site):
    class Ordered(ModelAdmin):
        list_display = ["id", "writer"]

        @display(ordering="author__name")
        def writer(self, obj):
            return obj.author.name

    admin = make_site(overrides={"models.Book": Ordered}).get("models.Book")
    assert build_query(admin, parse_list_params(admin, {"o": "-2"}), None).ordering == [
        Order("author__name", True),
        Order("id", True),
    ]
    assert build_query(admin, ListParams("", 1, [], {}), None).joins == []


async def test_explicit_ordering_runs(db, site, adapter, books):
    result = await listed(site.get("models.Book"), adapter, {"o": "2"})
    assert [row.title for row in result.rows] == sorted(book.title for book in books)


def test_joins_for_fk_and_path_columns(site_with_overrides, make_site):
    assert build_query(site_with_overrides.get("models.Book"), ListParams("", 1, [], {}), None).joins == ["author"]
    book = admin_for(
        make_site,
        "models.Book",
        list_display=["id", "author", "publisher", "title"],
        list_select_related=["author"],
        search_fields=["author__name"],
        list_filter=["publisher"],
    )
    assert build_query(book, ListParams("x", 1, [], {"publisher": "1"}), None).joins == ["author", "publisher"]
    review = admin_for(make_site, "models.Review", list_display=["id", "book", "book__author__name", "book__title"])
    assert build_query(review, ListParams("", 1, [], {}), None).joins == ["book__author"]
    nested = admin_for(make_site, "models.Review", list_display=["id", "book__author"], list_select_related=["book"])
    assert build_query(nested, ListParams("", 1, [], {}), None).joins == ["book__author"]
    assert build_query(make_site().get("models.Book"), ListParams("", 1, [], {}), None).joins == []


async def test_a_page_of_thirty_rows_runs_a_constant_number_of_queries(db, make_site, adapter, shelf, count_queries):
    admin = admin_for(
        make_site, "models.Book", list_display=["id", "title", "author", "publisher__name"], list_per_page=30
    )
    with count_queries() as counter:
        result = await listed(admin, adapter)
    assert counter.count <= 3
    assert len(result.rows) == 30
    by_id = {book.id: book for book in shelf}
    for row, cells in zip(result.rows, texts(result)):
        book = by_id[row.id]
        assert cells == [str(book.id), book.title, (await book.author).name, (await book.publisher).name]


@pytest.mark.parametrize(
    "page, titles, has_next",
    [
        (1, [f"Shelf {n:02d}" for n in range(30, 20, -1)], True),
        (2, [f"Shelf {n:02d}" for n in range(20, 10, -1)], True),
        (3, [f"Shelf {n:02d}" for n in range(10, 0, -1)], False),
        (4, [], False),
        (1000, [], False),
    ],
)
async def test_paging(db, make_site, adapter, shelf, page, titles, has_next):
    admin = admin_for(make_site, "models.Book", list_per_page=10)
    result = await listed(admin, adapter, {"p": str(page)})
    assert [row.title for row in result.rows] == titles
    assert result.page == PageInfo(page=page, per_page=10, total=30, approximate=None, has_next=has_next, pages=3)


async def test_partial_last_page(db, make_site, adapter, shelf):
    admin = admin_for(make_site, "models.Book", list_per_page=7)
    result = await listed(admin, adapter, {"p": "5"})
    assert len(result.rows) == 2 and result.page.pages == 5 and not result.page.has_next


async def test_paging_fetches_one_extra_row(db, make_site, adapter, shelf, monkeypatch):
    admin = admin_for(make_site, "models.Book", list_per_page=10)
    spy = AsyncMock(wraps=adapter.query)
    monkeypatch.setattr(adapter, "query", spy)
    await listed(admin, adapter, {"p": "3"})
    spy.assert_awaited_once()
    assert spy.await_args.args[2:] == (20, 11)


@pytest.mark.parametrize(
    "estimate, query_string, total, approximate, estimated",
    [
        (None, {}, 5, None, True),
        (50, {}, 5, None, True),
        (THRESHOLD, {}, 5, None, True),
        (THRESHOLD + 1, {}, None, THRESHOLD + 1, True),
        (240_000, {"q": "978-0001"}, 1, None, False),
        (240_000, {"status": "draft"}, 2, None, False),
    ],
)
async def test_counting_rule(db, site, adapter, books, monkeypatch, estimate, query_string, total, approximate, estimated):
    monkeypatch.setattr(adapter, "estimate_count", AsyncMock(return_value=estimate))
    monkeypatch.setattr(adapter, "count", AsyncMock(wraps=adapter.count))
    monkeypatch.setattr(adapter, "count_up_to", AsyncMock(wraps=adapter.count_up_to))
    admin = site.get("models.Book")
    result = await listed(admin, adapter, query_string)
    assert result.page.total == total and result.page.approximate == approximate
    assert result.page.pages == (None if total is None else 1)
    assert adapter.estimate_count.await_count == (1 if estimated else 0)
    assert adapter.count.await_count == (1 if estimated and total is not None else 0)
    assert adapter.count_up_to.await_count == (0 if estimated else 1)
    if not estimated:
        assert adapter.count_up_to.await_args.args[2] == THRESHOLD + 1


async def test_a_search_or_filter_counts_at_most_the_threshold(db, make_site, adapter, shelf, monkeypatch):
    monkeypatch.setattr(adapter, "count", AsyncMock(side_effect=AssertionError("full count")))
    admin = admin_for(make_site, "models.Book", list_per_page=10)
    result = await listed(admin, adapter, {"q": "shelf"}, threshold=20)
    assert result.page.total is None and result.page.approximate is None and result.page.at_least == 20
    assert result.page.pages is None and result.page.has_next and len(result.rows) == 10
    exact = await listed(admin, adapter, {"q": "shelf"}, threshold=len(await Book.all()))
    assert exact.page.total == len(await Book.all()) and exact.page.at_least is None


async def test_an_estimate_above_the_threshold_skips_the_count(db, site, adapter, books, monkeypatch):
    monkeypatch.setattr(adapter, "estimate_count", AsyncMock(return_value=240_000))
    monkeypatch.setattr(adapter, "count", AsyncMock(side_effect=AssertionError("exact count")))
    result = await listed(site.get("models.Book"), adapter)
    assert len(result.rows) == 5 and result.page.pages is None and not result.page.has_next


class Formats(ModelAdmin):
    list_display = [
        "title",
        "price",
        "status",
        "published_on",
        "author",
        "publisher",
        "nothing",
        "yes",
        "aware",
        "naive",
        "day",
        "member",
        "long",
        "markup",
        "number",
        "amount",
        "flag",
        "broken",
        "later",
        "broken_flag",
    ]
    list_display_links = ["title", "author"]

    def nothing(self, obj):
        return None

    def yes(self, obj):
        return False

    def aware(self, obj):
        return datetime(2026, 12, 1, 3, 30, 59, tzinfo=timezone(timedelta(hours=5)))

    def naive(self, obj):
        return datetime(2026, 12, 1, 3, 30, 59)

    def day(self, obj):
        return date(2026, 12, 1)

    def member(self, obj):
        return Level.high

    def long(self, obj):
        return "x" * 100

    def markup(self, obj):
        return "<b>&amp;</b>"

    def number(self, obj):
        return 2.5

    def amount(self, obj):
        return Decimal("1.5E+3")

    @display(boolean=True)
    def flag(self, obj):
        return obj.title

    def broken(self, obj):
        raise RuntimeError("boom")

    async def later(self, obj):
        await asyncio.sleep(0)
        return f"later {obj.title}"

    @display(boolean=True)
    def broken_flag(self, obj):
        raise ValueError("boom")


async def test_cell_formatting(db, make_site, adapter, books):
    admin = make_site(overrides={"models.Book": Formats}).get("models.Book")
    result = await listed(admin, adapter, {"o": "1"})
    row = dict(zip(Formats.list_display, result.cells[0]))
    assert result.rows[0].title == "Anna Karenina"
    assert row["title"] == Cell("Anna Karenina", None, True)
    assert row["price"].text in ("20.00", "20") and row["price"].boolean is None
    assert row["status"] == Cell("published", None, False)
    assert row["published_on"] == Cell("1878-01-01", None, False)
    assert row["author"] == Cell("Leo Tolstoy", None, True)
    assert row["publisher"] == Cell("-", None, False)
    assert row["nothing"] == Cell("-", None, False)
    assert row["yes"] == Cell("", False, False)
    assert row["aware"] == Cell("2026-11-30 22:30", None, False)
    assert row["naive"] == Cell("2026-12-01 03:30", None, False)
    assert row["day"] == Cell("2026-12-01", None, False)
    assert row["member"] == Cell("high", None, False)
    assert row["long"] == Cell("x" * 79 + "…", None, False)
    assert row["markup"] == Cell("<b>&amp;</b>", None, False)
    assert row["number"] == Cell("2.5", None, False)
    assert row["amount"] == Cell("1500", None, False)
    assert row["flag"] == Cell("", True, False)
    assert row["broken"] == Cell("(error)", None, False)
    assert row["later"] == Cell("later Anna Karenina", None, False)
    assert row["broken_flag"] == Cell("(error)", None, False)
    assert dict(zip(Formats.list_display, result.cells[1]))["publisher"] == Cell("Penguin", None, False)


async def test_text_of_exactly_eighty_characters_is_kept(db, make_site, adapter, author):
    await Book.create(title="t" * 80, isbn="80", price=1, status="draft", author=author)
    await Book.create(title="u" * 81, isbn="81", price=1, status="draft", author=author)
    result = await listed(admin_for(make_site, "models.Book", list_display=["title"]), adapter, {"o": "1"})
    assert texts(result) == [["t" * 80], ["u" * 79 + "…"]]


async def test_bool_fields_and_datetime_fields(kinds_site, adapter):
    await Gadget.create(code="g-1", happened_at=datetime(2026, 1, 2, 10, 5, tzinfo=UTC), ratio=0.5)
    built = kinds_site({"kinds.Gadget": admin_class(list_display=["code", "happened_at", "ratio", "level", "owner"])})
    result = await listed(built.get("kinds.Gadget"), adapter)
    assert texts(result) == [["g-1", "2026-01-02 10:05", "0.5", "-", "-"]]


async def test_bool_field_cell(db, site, adapter):
    await Account.create(email="a@b.uz", is_active=True)
    result = await listed(site.get("models.Account"), adapter)
    columns = [column.name for column in site.get("models.Account").list_columns]
    row = dict(zip(columns, result.cells[0]))
    assert row["is_active"] == Cell("", True, False) and row["is_superuser"] == Cell("", False, False)


async def test_a_method_raising_cancelled_error_is_not_swallowed(db, make_site, adapter, books):
    class Cancelling(ModelAdmin):
        list_display = ["id", "stop"]

        def stop(self, obj):
            raise asyncio.CancelledError

    admin = make_site(overrides={"models.Book": Cancelling}).get("models.Book")
    with pytest.raises(asyncio.CancelledError):
        await listed(admin, adapter)


async def test_null_relations_in_path_columns(db, make_site, adapter, books):
    await Review.create(body="orphan", rating=1, book=None)
    await Review.create(body="kept", rating=5, book=books[0])
    admin = admin_for(
        make_site, "models.Review", list_display=["body", "book", "book__author__name", "book__publisher__name", "book__author"]
    )
    assert texts(await listed(admin, adapter, {"o": "1"})) == [
        ["kept", "War and Peace", "Leo Tolstoy", "Penguin", "Leo Tolstoy"],
        ["orphan", "-", "-", "-", "-"],
    ]


async def test_unloaded_relations_show_the_stored_key(db, site_with_overrides, make_site, adapter, books, monkeypatch, count_queries):
    original = adapter.query

    async def without_joins(model, query, offset, limit):
        return await original(model, Query(query.filters, query.search, query.ordering, []), offset, limit)

    monkeypatch.setattr(adapter, "query", without_joins)
    admin = admin_for(make_site, "models.Book", list_display=["title", "author", "publisher", "author__name"])
    with count_queries() as counter:
        result = await listed(admin, adapter, {"o": "1"})
    assert counter.count <= 3
    anna = books[1]
    assert texts(result)[0] == ["Anna Karenina", str(anna.author_id), "-", str(anna.author_id)]


async def test_search_length_and_word_caps(db, site_with_overrides, adapter, books):
    admin = site_with_overrides.get("models.Book")
    at_length = "w" * 200
    assert (await listed(admin, adapter, {"q": at_length})).rows == []
    assert "'q'" in bad_request(admin, {"q": at_length + "w"})
    ten = " ".join(["war"] * 9 + ['"and peace"'])
    assert [row.title for row in (await listed(admin, adapter, {"q": ten})).rows] == ["War and Peace"]
    assert "'q'" in bad_request(admin, {"q": ten + " war"})
    for text in (at_length + "w", ten + " war"):
        with pytest.raises(BadRequest) as caught:
            await run_list(admin, adapter, ListParams(text, 1, [], {}), None, THRESHOLD)
        assert "'q'" in str(caught.value)


async def test_a_thousand_words_are_a_bad_request_not_a_crash(db, site_with_overrides, adapter, books):
    admin = site_with_overrides.get("models.Book")
    with pytest.raises(BadRequest):
        parse_list_params(admin, {"q": " ".join(["a"] * 1000)})
    with pytest.raises(BadRequest):
        await run_list(admin, adapter, ListParams(" ".join(["a"] * 1000), 1, [], {}), None, THRESHOLD)


def test_search_without_search_fields_is_a_bad_request(make_site):
    admin = admin_for(make_site, "models.Book", search_fields=[])
    assert "'q'" in bad_request(admin, {"q": "war"})
    assert parse_list_params(admin, {"q": "  "}).search == ""


async def test_exact_search_respects_integer_bounds(kinds_site, adapter):
    await Gadget.create(code="edge", count=2**31 - 1, small=2**15 - 1, big=2**40)
    await Gadget.create(code="low", count=-(2**31), small=-(2**15), big=-(2**63))
    admin = kinds_site({"kinds.Gadget": admin_class(search_fields=["=count", "=small", "=big"])}).get("kinds.Gadget")

    def paths(word):
        return [f.path for f in build_query(admin, ListParams(word, 1, [], {}), None).search[0]]

    assert paths("32767") == ["count", "small", "big"] and paths("32768") == ["count", "big"]
    assert paths("-32768") == ["count", "small", "big"] and paths("-32769") == ["count", "big"]
    assert paths(str(2**31 - 1)) == ["count", "big"] and paths(str(2**31)) == ["big"]
    assert paths(str(2**63 - 1)) == ["big"] and paths(str(2**63)) == ["id"]
    assert paths(str(-(2**63))) == ["big"] and paths(str(-(2**63) - 1)) == ["id"]

    async def codes(word):
        return [row.code for row in (await listed(admin, adapter, {"q": word})).rows]

    assert await codes("32767") == ["edge"] and await codes("32768") == []
    assert await codes(str(2**31 - 1)) == ["edge"] and await codes(str(-(2**31))) == ["low"]
    assert await codes(str(2**40)) == ["edge"] and await codes(str(-(2**63))) == ["low"]
    assert await codes(str(2**63)) == []


async def test_exact_search_on_decimals_respects_scale_and_bounds(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", search_fields=["=price"])

    def values(word):
        return [f.value for f in build_query(admin, ListParams(word, 1, [], {}), None).search[0]]

    assert values("25") == [Decimal("25")] and values("25.000") == [Decimal("25.000")]
    assert build_query(admin, ListParams("25.001", 1, [], {}), None).search == [[Filter("id", "in", [])]]
    assert build_query(admin, ListParams("99999999.99", 1, [], {}), None).search[0][0].path == "price"
    assert build_query(admin, ListParams("100000000", 1, [], {}), None).search == [[Filter("id", "in", [])]]
    assert [row.title for row in (await listed(admin, adapter, {"q": "25.000"})).rows] == ["War and Peace"]
    assert (await listed(admin, adapter, {"q": "18.501"})).rows == []


async def test_self_referencing_big_int_key_filter(kinds_site, adapter):
    root = await Chain.create(id=2**40, name="root")
    await Chain.create(id=2**40 + 1, name="child", parent=root)
    await Chain.create(id=1, name="alone")
    admin = kinds_site({"kinds.Chain": admin_class(list_filter=["parent"])}).get("kinds.Chain")
    assert build_query(admin, parse_list_params(admin, {"parent": str(2**40)}), None).filters == [
        Filter("parent", "eq", 2**40)
    ]
    assert [row.name for row in (await listed(admin, adapter, {"parent": str(2**40)})).rows] == ["child"]
    assert [row.name for row in (await listed(admin, adapter, {"parent": "null"}, None)).rows] == ["root", "alone"]
    assert "'parent'" in bad_request(admin, {"parent": str(2**63)})


async def test_build_query_is_exactly_what_run_list_executes(kinds_site, adapter, monkeypatch):
    gadget = await Gadget.create(code="g-1")
    await Sticker.create(gadget=gadget)
    await Profile.create(gadget=gadget, note="n")
    built = kinds_site(
        {
            "kinds.Sticker": admin_class(list_filter=["gadget"], search_fields=["=gadget__id", "=id"]),
            "kinds.Pairing": admin_class(list_filter=["left", "right"], search_fields=["=left__count"]),
            "kinds.Chain": admin_class(list_filter=["parent"]),
        }
    )
    spy = AsyncMock(wraps=adapter.query)
    monkeypatch.setattr(adapter, "query", spy)
    cases = [
        ("kinds.Sticker", {"gadget": "g-1", "q": f'{gadget.id} 7 "x"', "o": "-1"}),
        ("kinds.Pairing", {"left": str(gadget.id), "right": "g-1", "q": "3"}),
        ("kinds.Profile", {"q": str(gadget.id)}),
        ("kinds.Chain", {"parent": str(2**40), "q": "5"}),
    ]
    for key, query_string in cases:
        admin = built.get(key)
        params = parse_list_params(admin, query_string)
        await run_list(admin, adapter, params, None, THRESHOLD)
        assert spy.await_args.args[1] == build_query(admin, params, None)
    sticker_query = spy.await_args_list[0].args[1]
    assert sticker_query.filters == [Filter("gadget", "eq", "g-1")]
    assert sticker_query.search[0] == [Filter("gadget__id", "eq", gadget.id)]
    profile_query = spy.await_args_list[2].args[1]
    assert profile_query.search == [[Filter("gadget", "eq", gadget.id)]]


async def test_failing_cells_are_logged(db, make_site, adapter, books, monkeypatch, caplog):
    class Failing(ModelAdmin):
        list_display = ["title", "author", "broken"]

        def broken(self, obj):
            raise RuntimeError("boom")

    def bad_repr(obj):
        raise LookupError("relation not loaded")

    admin = make_site(overrides={"models.Book": Failing}).get("models.Book")
    monkeypatch.setattr(adapter, "repr_of", bad_repr)
    with caplog.at_level("ERROR", logger="devadmin"):
        result = await listed(admin, adapter, {"o": "1"})
    assert texts(result)[0] == ["Anna Karenina", "(error)", "(error)"]
    messages = [(record.getMessage(), record.exc_info[0]) for record in caplog.records]
    assert ("list column 'author' of models.Book failed", LookupError) in messages
    assert ("list column 'broken' of models.Book failed", RuntimeError) in messages


async def test_fk_filter_on_a_string_key_respects_its_length(kinds_site, adapter):
    gadget = await Gadget.create(code="g-1")
    await Sticker.create(gadget=gadget)
    admin = kinds_site({"kinds.Sticker": admin_class(list_filter=["gadget"])}).get("kinds.Sticker")
    assert "'gadget'" in bad_request(admin, {"gadget": "x" * 11})
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, ListParams("", 1, [], {"gadget": "x" * 11}), None, THRESHOLD)
    assert "'gadget'" in str(caught.value)
    result = await listed(admin, adapter, {"gadget": "x" * 10})
    assert result.rows == [] and result.page.total == 0


async def test_blank_hand_built_search_is_not_given(db, make_site, site_with_overrides, adapter, books):
    assert build_query(site_with_overrides.get("models.Book"), ListParams(" \t ", 1, [], {}), None).search == []
    unsearchable = admin_for(make_site, "models.Book", search_fields=[])
    result = await run_list(unsearchable, adapter, ListParams("   ", 1, [], {}), None, THRESHOLD)
    assert len(result.rows) == 5


@pytest.mark.parametrize("kind", [FieldType.DATE, FieldType.FLOAT, FieldType.UNSUPPORTED, FieldType.JSON])
def test_exact_search_on_a_key_of_an_unreadable_type_does_not_match(site, kind):
    admin = site.get("models.Book")
    fake = dataclasses.replace(admin.pk, type=kind)
    entries = [SearchEntry("exact", "id", fake, fake), admin.search_entries[1]]
    faked = dataclasses.replace(admin, search_entries=entries)
    assert build_query(faked, ListParams("2026-01-01", 1, [], {}), None).search == [
        [Filter("isbn", "istartswith", "2026-01-01")]
    ]
    only_key = dataclasses.replace(admin, search_entries=entries[:1])
    assert build_query(only_key, ListParams("1.5", 1, [], {}), None).search == [[Filter("id", "in", [])]]


async def test_a_model_with_an_unstored_foreign_key_lists(kinds_site, adapter):
    built = kinds_site()
    admin = built.get("kinds.Pointer")
    assert [column.name for column in admin.list_columns] == ["id"] and admin.filter_names == []
    result = await listed(admin, adapter, {"q": "1", "o": "-1"})
    assert result.rows == [] and result.page.total == 0
    with pytest.raises(ConfigError):
        kinds_site({"kinds.Pointer": admin_class(list_filter=["prof"])})


@pytest.mark.parametrize(
    "query_string",
    [{"author": "3"}, {"q": "1.25"}, {"q": "Peace 1.25"}],
    ids=["fk-filter", "exact-search", "search-with-a-second-word"],
)
async def test_a_value_rejected_by_a_host_validator_is_a_bad_request(db, make_site, adapter, books, monkeypatch, query_string):
    from tortoise.exceptions import ValidationError
    from tortoise.validators import MinValueValidator

    admin = admin_for(make_site, "models.Book", list_filter=["author"], search_fields=["title", "=price"])
    monkeypatch.setattr(Book._meta.fields_map["author_id"], "validators", [MinValueValidator(1000)])
    monkeypatch.setattr(Book._meta.fields_map["price"], "validators", [MinValueValidator(Decimal("2"))])
    params = parse_list_params(admin, query_string)
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, params, None, THRESHOLD)
    assert str(caught.value) == "invalid filter or search value"
    assert not isinstance(caught.value.__cause__, ValidationError)
    assert not isinstance(caught.value.__context__, ValidationError)


async def test_a_rejected_value_from_count_is_a_bad_request(db, site, adapter, books, monkeypatch):
    from devadmin.adapters.base import RejectedValue

    monkeypatch.setattr(adapter, "count_up_to", AsyncMock(side_effect=RejectedValue("rejected")))
    admin = site.get("models.Book")
    with pytest.raises(BadRequest) as caught:
        await run_list(admin, adapter, parse_list_params(admin, {"q": "War"}), None, THRESHOLD)
    assert str(caught.value) == "invalid filter or search value"


@pytest.mark.parametrize("method", ["query", "count_up_to"])
async def test_a_plain_value_error_from_the_adapter_is_not_a_bad_request(db, site, adapter, books, monkeypatch, method):
    monkeypatch.setattr(adapter, method, AsyncMock(side_effect=ValueError("unknown field 'nope' in path 'nope'")))
    admin = site.get("models.Book")
    with pytest.raises(ValueError, match="unknown field") as caught:
        await run_list(admin, adapter, parse_list_params(admin, {"q": "War"}), None, THRESHOLD)
    assert not isinstance(caught.value, BadRequest)


async def test_a_bad_filter_path_from_the_host_is_not_a_bad_request(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", get_queryset_filters=lambda self, request: [Filter("nope", "eq", 1)])
    with pytest.raises(ValueError, match="unknown field") as caught:
        await listed(admin, adapter)
    assert not isinstance(caught.value, BadRequest)


async def test_a_stored_value_the_field_cannot_read_is_not_a_bad_request(db, site, adapter, books, monkeypatch):
    def unreadable(value):
        raise ValueError(f"{value!r} is not a valid Status")

    monkeypatch.setattr(Book._meta.fields_map["status"], "to_python_value", unreadable)
    with pytest.raises(ValueError, match="is not a valid Status") as caught:
        await listed(site.get("models.Book"), adapter)
    assert not isinstance(caught.value, BadRequest)


@pytest.mark.parametrize("raw, page", [("", 1), ("1", 1), ("25", 25), ("201", 201), ("000003", 3), ("1001", 1001)])
def test_parse_page_reads_what_the_list_page_reads(site, raw, page):
    from devadmin.core.listing import _page, parse_page

    assert parse_page(raw, 10) == page == _page(admin_for_per_page(site, 10), raw)


@pytest.mark.parametrize("raw", ["0", "-1", "1.5", "abc", " 2", "2 ", "+2", "1002", "100001", "1e3", "２", "9" * 5000])
def test_parse_page_rejects_what_the_list_page_rejects(site, raw):
    from devadmin.core.listing import _page, parse_page

    with pytest.raises(BadRequest) as public:
        parse_page(raw, 10)
    with pytest.raises(BadRequest) as private:
        _page(admin_for_per_page(site, 10), raw)
    assert str(public.value) == str(private.value)
    assert str(public.value).startswith("parameter 'p': ")


def test_parse_page_caps_by_the_given_page_size():
    from devadmin.core.listing import parse_page

    assert parse_page("201", 50) == 201
    with pytest.raises(BadRequest) as caught:
        parse_page("202", 50)
    assert str(caught.value) == (
        "parameter 'p': '202' starts beyond row 10000; narrow the search or the filters to reach later rows"
    )


def admin_for_per_page(site, per_page):
    import dataclasses

    return dataclasses.replace(site.get("models.Book"), list_per_page=per_page)


async def test_aware_date_times_are_shown_in_the_display_zone(db, make_site, adapter, books):
    admin = make_site(overrides={"models.Book": Formats}).get("models.Book")
    params = parse_list_params(admin, {"o": "1"})
    result = await run_list(admin, adapter, params, None, THRESHOLD, zone=ZoneInfo("Europe/Berlin"))
    row = dict(zip(Formats.list_display, result.cells[0]))
    assert row["aware"] == Cell("2026-11-30 23:30", None, False) and row["aware"].zoned
    assert row["naive"] == Cell("2026-12-01 03:30", None, False) and not row["naive"].zoned
    assert row["day"] == Cell("2026-12-01", None, False) and not row["day"].zoned
    assert result.zoned


async def test_a_list_without_aware_date_times_says_so(db, make_site, adapter, books):
    admin = admin_for(make_site, "models.Book", list_display=["title", "published_on"])
    result = await run_list(admin, adapter, parse_list_params(admin, {}), None, THRESHOLD, zone=ZoneInfo("Asia/Tashkent"))
    assert not result.zoned


async def test_date_time_fields_follow_the_display_zone(kinds_site, adapter):
    await Gadget.create(code="g-1", happened_at=datetime(2026, 1, 2, 22, 5, tzinfo=UTC))
    built = kinds_site({"kinds.Gadget": admin_class(list_display=["code", "happened_at"])})
    admin = built.get("kinds.Gadget")
    result = await run_list(admin, adapter, parse_list_params(admin, {}), None, THRESHOLD, zone=ZoneInfo("Asia/Tashkent"))
    assert texts(result) == [["g-1", "2026-01-03 03:05"]] and result.zoned


class Extremes(ModelAdmin):
    list_display = ["title", "latest", "earliest"]

    def latest(self, obj):
        return datetime.max.replace(tzinfo=UTC)

    def earliest(self, obj):
        return datetime.min.replace(tzinfo=UTC)


@pytest.mark.parametrize("zone, latest, earliest", [
    (ZoneInfo("Asia/Tashkent"), Cell("9999-12-31 23:59 UTC", None, False), Cell("0001-01-01 04:37", None, False)),
    (ZoneInfo("America/New_York"), Cell("9999-12-31 18:59", None, False), Cell("0001-01-01 00:00 UTC", None, False)),
])
async def test_a_date_time_the_zone_cannot_hold_is_shown_in_utc(db, make_site, adapter, books, caplog, zone, latest, earliest):
    admin = make_site(overrides={"models.Book": Extremes}).get("models.Book")
    result = await run_list(admin, adapter, parse_list_params(admin, {"o": "1"}), None, THRESHOLD, zone=zone)
    row = dict(zip(Extremes.list_display, result.cells[0]))
    assert (row["latest"], row["earliest"]) == (latest, earliest)
    assert row["latest"].zoned is not latest.text.endswith(" UTC")
    assert row["earliest"].zoned is not earliest.text.endswith(" UTC")
    assert "failed" not in caplog.text


def test_a_date_time_that_overflows_in_utc_too_keeps_its_own_offset():
    moment = datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5)))
    assert display_text(moment, None, ZoneInfo("America/New_York")) == "0001-01-01 00:00 UTC+05:00"
    assert display_text(moment, None, ZoneInfo("America/New_York"), iso=True) == "0001-01-01T00:00:00+05:00"
    assert display_text(datetime.max.replace(tzinfo=UTC), None, ZoneInfo("Asia/Tashkent"), iso=True) == (
        "9999-12-31T23:59:59.999999+00:00"
    )


async def test_the_last_page_that_can_be_opened_has_no_next_page(db, make_site, adapter, shelf, monkeypatch):
    monkeypatch.setattr("devadmin.core.listing._MAX_OFFSET", 10)
    admin = admin_for(make_site, "models.Book", list_per_page=10)
    assert (await listed(admin, adapter, {"p": "1"})).page.has_next
    last = await listed(admin, adapter, {"p": "2"})
    assert len(last.rows) == 10 and not last.page.has_next
    assert "starts beyond row 10" in bad_request(admin, {"p": "3"})
