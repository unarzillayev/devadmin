import asyncio
import csv
import io
import logging
import re
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from html import unescape
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest

from devadmin import ModelAdmin, SimpleFilter, display
from devadmin.adapters.base import Filter
from devadmin.adapters.tortoise.models import DevadminAction
from devadmin.core import export as export_module
from devadmin.core.export import ExportFailed
from tests.app.admin import BookAdmin
from tests.app.kinds import CharKey, Gadget, Level
from tests.app.models import Account, Author, Book, Status
from tests.conftest import login
from tests.test_web_history import entries_of

LIST = "/dev-admin/m/models.Book/"
EXPORT = "/dev-admin/m/models.Book/export.csv"
BOM = b"\xef\xbb\xbf"


def rows_of(response) -> list[list[str]]:
    assert response.status_code == 200, response.text
    assert response.content.startswith(BOM)
    return list(csv.reader(io.StringIO(response.content[len(BOM):].decode("utf-8"), newline="")))


def export_link(html: str) -> str | None:
    match = re.search(r'<a class="button export" href="([^"]*)" hx-boost="false">Export CSV</a>', html)
    return None if match is None else unescape(match[1])


def header_labels(html: str) -> list[str]:
    head = re.search(r"<thead>(.*?)</thead>", html, re.S)[1]
    cells = re.findall(r'<th scope="col"(?![^>]*class="select")[^>]*>(.*?)</th>', head, re.S)
    return [unescape(re.sub(r"<[^>]+>", "", cell)).strip() for cell in cells]


class PagedBookAdmin(BookAdmin):
    list_per_page = 2


class PublishedOnlyBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        return [Filter("status", "eq", Status.published)]


class NoExportBookAdmin(BookAdmin):
    export = False


class HiddenBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return False


class LabelledBookAdmin(BookAdmin):
    label = "Kitob"
    label_plural = "Kitob turlari"


class CyrillicBookAdmin(BookAdmin):
    label_plural = "Книги"


class ValuesBookAdmin(ModelAdmin):
    list_display = ["id", "title", "price", "status", "published_on", "publisher", "author", "is_cheap", "nothing", "later"]

    @display(label="Cheap", boolean=True)
    def is_cheap(self, obj):
        return obj.price < 16

    def nothing(self, obj):
        return None

    async def later(self, obj):
        await asyncio.sleep(0)
        return f"later {obj.title}"


class FormulaAdmin(ModelAdmin):
    list_display = ["name", "bio", "formula", "number", "amount", "negative", "evil_number", "total"]
    ordering = ["id"]

    @display(label="=Label")
    def formula(self, obj):
        return "=HYPERLINK(\"http://x\")"

    def number(self, obj):
        return -3

    def amount(self, obj):
        return Decimal("-1.50")

    def negative(self, obj):
        return -0.25

    def evil_number(self, obj):
        return EvilInt(5)

    def total(self, obj):
        return float("-inf")


class EvilInt(int):
    def __str__(self):
        return "-1+cmd|' /C calc'!A0"


class BrokenColumnAdmin(BookAdmin):
    list_display = ["id", "title", "broken"]

    def broken(self, obj):
        raise RuntimeError("secret column failure")


async def test_the_list_links_to_the_export_with_its_own_query(logged_in, books):
    page = await logged_in.get(LIST, params={"q": "a", "status": "published", "o": "-2", "p": "1"})
    link = export_link(page.text)
    assert link is not None and urlsplit(link).path == EXPORT
    assert parse_qs(urlsplit(link).query) == {"q": ["a"], "status": ["published"], "o": ["-2"]}
    assert export_link((await logged_in.get(LIST)).text) == EXPORT


async def test_the_export_answers_with_a_csv_attachment(logged_in, books):
    response = await logged_in.get(EXPORT)
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    assert re.fullmatch(r'attachment; filename="books-\d{8}-\d{6}\.csv"', response.headers["content-disposition"])
    assert response.headers["content-security-policy"].startswith("default-src 'self'")
    body = response.content
    assert body.startswith(BOM) and body.count(b"\r\n") == 6 and b"\n" not in body.replace(b"\r\n", b"")
    assert body.endswith(b"\r\n")


async def test_the_header_row_is_the_list_header(logged_in, books):
    page = await logged_in.get(LIST)
    rows = rows_of(await logged_in.get(EXPORT))
    assert rows[0] == header_labels(page.text) == ["Id", "Title", "Author name", "Cheap"]


async def test_search_filters_and_ordering_are_those_of_the_list(logged_in, books):
    params = {"q": "a", "status": "published", "o": "2"}
    rows = rows_of(await logged_in.get(EXPORT, params=params))
    assert [row[1] for row in rows[1:]] == ["Anna Karenina", "Crime and Punishment", "War and Peace"]
    page = await logged_in.get(LIST, params=params)
    assert [row[0] for row in rows[1:]] == re.findall(r'name="selected" value="(\d+)"', page.text)
    descending = rows_of(await logged_in.get(EXPORT, params={"o": "-2"}))
    assert [row[1] for row in descending[1:]] == [
        "War and Peace", "The Idiot", "Hadji Murat", "Crime and Punishment", "Anna Karenina"
    ]
    default = rows_of(await logged_in.get(EXPORT))
    assert [int(row[0]) for row in default[1:]] == sorted((book.id for book in books), reverse=True)


async def test_every_page_is_exported(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": PagedBookAdmin})
    page = await client.get(LIST)
    assert page.text.count('name="selected"') == 2
    rows = rows_of(await client.get(EXPORT, params={"p": "2"}))
    assert len(rows) == 6


def selected_keys(html: str) -> list[str]:
    return re.findall(r'name="selected" value="([^"]+)"', html)


def spy_queries(monkeypatch, adapter, before=None):
    calls = []
    original = type(adapter).query

    async def spy(self, model, query, offset, limit):
        calls.append((offset, limit, query))
        if before is not None:
            await before(len(calls))
        return await original(self, model, query, offset, limit)

    monkeypatch.setattr(type(adapter), "query", spy)
    return calls


async def test_keys_are_read_once_and_rows_in_batches_by_key(logged_in, books, monkeypatch):
    assert export_module.EXPORT_BATCH == 900
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    adapter = logged_in.devadmin.adapter
    keys_calls = []
    original_keys = type(adapter).query_keys

    async def spy_keys(self, model, query, limit):
        keys_calls.append(limit)
        return await original_keys(self, model, query, limit)

    async def no_count(model, query):
        raise AssertionError("counted")

    monkeypatch.setattr(type(adapter), "query_keys", spy_keys)
    monkeypatch.setattr(adapter, "count", no_count)
    calls = spy_queries(monkeypatch, adapter)
    rows = rows_of(await logged_in.get(EXPORT, params={"o": "2"}))
    assert [row[1] for row in rows[1:]] == [
        "Anna Karenina", "Crime and Punishment", "Hadji Murat", "The Idiot", "War and Peace"
    ]
    assert keys_calls == [100_001]
    assert [(offset, limit) for offset, limit, _ in calls] == [(0, 2), (0, 2), (0, 1)]
    for _, _, query in calls:
        assert query.search == [] and query.ordering == [] and "author" in query.joins
        assert query.filters[-1].op == "in" and len(query.filters[-1].value) <= 2


async def test_equal_sort_values_across_a_batch_boundary_keep_the_list_order(logged_in, books, monkeypatch):
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    for direction in ("3", "-3", "3.-2"):
        rows = rows_of(await logged_in.get(EXPORT, params={"o": direction}))
        keys = [row[0] for row in rows[1:]]
        assert len(keys) == len(set(keys)) == 5
        assert keys == selected_keys((await logged_in.get(LIST, params={"o": direction})).text)


async def test_rows_changed_during_the_stream_are_never_repeated(logged_in, books, author, monkeypatch, adapter):
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    ordered = sorted(books, key=lambda book: book.title)

    async def change(call):
        if call == 1:
            await Book.filter(id=ordered[3].id).delete()
            await Book.create(title="Aaa new", isbn="new", price=1, status="draft", author=author)
            await Book.filter(id=ordered[4].id).update(title="Aa moved first")

    spy_queries(monkeypatch, logged_in.devadmin.adapter, change)
    rows = rows_of(await logged_in.get(EXPORT, params={"o": "2"}))
    assert [row[1] for row in rows[1:]] == [
        "Anna Karenina", "Crime and Punishment", "Hadji Murat", "Aa moved first"
    ]
    entry = (await adapter.history.recent(0, 10))[0]
    action = await DevadminAction.get(id=entry.action_id)
    assert action.meta["rows"] == 5


async def test_the_row_scope_applies(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": PublishedOnlyBookAdmin})
    rows = rows_of(await client.get(EXPORT))
    assert sorted(row[1] for row in rows[1:]) == ["Anna Karenina", "Crime and Punishment", "War and Peace"]
    assert rows_of(await client.get(EXPORT, params={"status": "draft"})) == [rows[0]]


async def test_values_are_plain_text(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": ValuesBookAdmin})
    rows = rows_of(await client.get(EXPORT, params={"o": "2"}))
    assert rows[0] == [
        "Id", "Title", "Price", "Status", "Published on", "Publisher", "Author", "Cheap", "Nothing", "Later"
    ]
    by_title = {row[1]: row for row in rows[1:]}
    anna = by_title["Anna Karenina"]
    assert anna[2] in ("20.00", "20") and anna[3:] == [
        "published", "1878-01-01", "", "Leo Tolstoy", "false", "", "later Anna Karenina"
    ]
    assert by_title["War and Peace"][5] == "Penguin"
    assert by_title["The Idiot"][4] == "" and by_title["The Idiot"][7] == "true"
    assert by_title["Crime and Punishment"][2] in ("18.50", "18.5")


async def test_long_text_is_not_cut(logged_in, author):
    await Book.create(title="t" * 200, isbn="long", price=1, status="draft", author=author)
    rows = rows_of(await logged_in.get(EXPORT))
    assert rows[1][1] == "t" * 200


async def test_date_times_are_iso_in_the_display_zone(make_kinds_logged_in):
    await Gadget.create(
        code="g-1",
        count=-5,
        ratio=-0.5,
        happened_at=datetime(2026, 1, 2, 22, 5, 7, tzinfo=UTC),
        level=Level.high,
        duration=timedelta(minutes=90),
    )
    admin = type(
        "GadgetAdmin",
        (ModelAdmin,),
        {"list_display": ["code", "count", "ratio", "happened_at", "level", "duration", "big"]},
    )
    client = make_kinds_logged_in(overrides={"kinds.Gadget": admin}, timezone="Asia/Tashkent")
    response = await client.get("/dev-admin/m/kinds.Gadget/export.csv")
    rows = rows_of(response)
    assert rows[1] == ["g-1", "-5", "-0.5", "2026-01-03T03:05:07+05:00", "high", "1:30:00", ""]
    assert re.fullmatch(r'attachment; filename="gadgets-\d{8}-\d{6}\.csv"', response.headers["content-disposition"])


@pytest.mark.postgres
async def test_time_fields_stay_as_stored(make_kinds_logged_in):
    await Gadget.create(code="g-1", at_time=time(9, 30, tzinfo=UTC))
    admin = type("GadgetAdmin", (ModelAdmin,), {"list_display": ["code", "at_time"]})
    client = make_kinds_logged_in(overrides={"kinds.Gadget": admin}, timezone="Asia/Tashkent")
    rows = rows_of(await client.get("/dev-admin/m/kinds.Gadget/export.csv"))
    page = await client.get("/dev-admin/m/kinds.Gadget/")
    assert rows[1][0] == "g-1" and f"<td>{rows[1][1]}</td>" in page.text
    assert rows[1][1].startswith("09:30:00")


async def test_the_file_name_carries_the_time_in_the_display_zone(make_logged_in, books):
    client = make_logged_in(timezone="Asia/Tashkent")
    zone = ZoneInfo("Asia/Tashkent")
    before = datetime.now(zone).replace(tzinfo=None, microsecond=0)
    response = await client.get(EXPORT)
    after = datetime.now(zone).replace(tzinfo=None)
    stamp = re.fullmatch(r'attachment; filename="books-(\d{8}-\d{6})\.csv"', response.headers["content-disposition"])[1]
    assert before <= datetime.strptime(stamp, "%Y%m%d-%H%M%S") <= after


async def test_formula_like_text_is_quoted_but_numbers_are_not(make_logged_in, db):
    for name in ["=SUM(A1:A2)", "+1", "-x", "@cmd", "\tTab", "\rReturn", "plain", "a=b"]:
        await Author.create(name=name)
    client = make_logged_in(overrides={"models.Author": FormulaAdmin})
    rows = rows_of(await client.get("/dev-admin/m/models.Author/export.csv"))
    assert rows[0] == ["Name", "Bio", "'=Label", "Number", "Amount", "Negative", "Evil number", "Total"]
    assert [row[0] for row in rows[1:]] == ["'=SUM(A1:A2)", "'+1", "'-x", "'@cmd", "'\tTab", "'\rReturn", "plain", "a=b"]
    assert rows[1][2:] == ["'=HYPERLINK(\"http://x\")", "-3", "-1.50", "-0.25", "'-1+cmd|' /C calc'!A0", "'-inf"]


@pytest.mark.parametrize("name", [
    " =1+1",
    "\n=1",
    "\r\n@x",
    "\u00a0+1",
    "\u3000-1",
    "\u2028=1",
    "\u2003\t=1",
    "\uff1d1+1",
    "\uff0b1",
    "\uff0d1",
    "\uff20x",
    " \uff1dx",
    "\ufe621",
])
async def test_formula_characters_after_whitespace_or_in_full_width_are_quoted(make_logged_in, db, name):
    await Author.create(name=name)
    client = make_logged_in(overrides={"models.Author": FormulaAdmin})
    rows = rows_of(await client.get("/dev-admin/m/models.Author/export.csv"))
    assert rows[1][0] == "'" + name


@pytest.mark.parametrize("name", [" plain", "\u00a0x", "a\uff1db", "", " ", "\u200b=1"])
async def test_text_without_a_leading_formula_character_is_left_alone(make_logged_in, db, name):
    await Author.create(name=name)
    client = make_logged_in(overrides={"models.Author": FormulaAdmin})
    rows = rows_of(await client.get("/dev-admin/m/models.Author/export.csv"))
    assert rows[1][0] == name


def test_the_numeric_exemption_is_unchanged():
    from devadmin.core.export import guarded

    assert guarded("-5.00", numeric=True) == "-5.00" and guarded("-1e-07", numeric=True) == "-1e-07"
    assert guarded(" -5", numeric=True) == "' -5" and guarded("\uff0d5", numeric=True) == "'\uff0d5"
    assert guarded("-5", numeric=False) == "'-5" and guarded("-inf", numeric=True) == "'-inf"


async def test_negative_numeric_fields_stay_numbers(make_logged_in, author):
    await Book.create(title="-Refund", isbn="-1", price=Decimal("-5.50"), status="draft", author=author)
    admin = type("PriceAdmin", (ModelAdmin,), {"list_display": ["title", "isbn", "price", "author__id"]})
    client = make_logged_in(overrides={"models.Book": admin})
    rows = rows_of(await client.get(EXPORT))
    assert rows[1] in (["'-Refund", "'-1", "-5.50", str(author.id)], ["'-Refund", "'-1", "-5.5", str(author.id)])


async def test_a_failing_column_is_marked_and_logged(make_logged_in, books, caplog):
    client = make_logged_in(overrides={"models.Book": BrokenColumnAdmin})
    with caplog.at_level(logging.ERROR, logger="devadmin"):
        rows = rows_of(await client.get(EXPORT))
    assert {row[2] for row in rows[1:]} == {"(error)"}
    assert "secret column failure" not in "".join(sum(rows, []))
    assert any("broken" in record.getMessage() for record in caplog.records)


async def test_sensitive_values_never_appear(logged_in, superuser):
    await Account.create(email="other@b.uz", password_hash="hash:topsecret", api_token="tok-secret-123")
    response = await logged_in.get("/dev-admin/m/models.Account/export.csv")
    rows = rows_of(response)
    assert "Api token" not in rows[0] and "Password hash" not in rows[0]
    assert b"topsecret" not in response.content and b"tok-secret-123" not in response.content
    assert b"other@b.uz" in response.content


async def test_more_rows_than_the_cap_is_refused_with_a_message(make_logged_in, books, adapter):
    client = make_logged_in(max_export_rows=4)
    response = await client.get(EXPORT, params={"status": "", "o": "2"})
    assert response.status_code == 303
    location = response.headers["location"]
    assert urlsplit(location).path == LIST and parse_qs(urlsplit(location).query) == {"o": ["2"]}
    page = await client.get(location)
    assert (
        '<p class="flash" role="status">The export was not made: it would have more than 4 rows.'
        " Narrow the search or the filters and try again.</p>"
    ) in page.text
    assert await adapter.history.recent(0, 10) == []
    narrowed = rows_of(await client.get(EXPORT, params={"status": "draft"}))
    assert len(narrowed) == 3


async def test_exactly_the_cap_is_exported(make_logged_in, books):
    client = make_logged_in(max_export_rows=5)
    assert len(rows_of(await client.get(EXPORT))) == 6


async def test_the_export_never_counts_the_table(make_logged_in, books, monkeypatch):
    client = make_logged_in(max_export_rows=2)
    adapter = client.devadmin.adapter

    async def no_count(model, query):
        raise AssertionError("counted")

    monkeypatch.setattr(adapter, "count", no_count)
    assert (await client.get(EXPORT)).status_code == 303
    assert len(rows_of(await client.get(EXPORT, params={"status": "draft"}))) == 3


async def test_rows_added_after_the_keys_are_read_never_cut_the_file_silently(make_logged_in, books, author, monkeypatch):
    client = make_logged_in(max_export_rows=5)
    adapter = client.devadmin.adapter
    original_keys = type(adapter).query_keys

    async def then_insert(self, model, query, limit):
        keys = await original_keys(self, model, query, limit)
        if not await Book.filter(isbn="late").exists():
            await Book.create(title="Late", isbn="late", price=1, status="draft", author=author)
        return keys

    monkeypatch.setattr(type(adapter), "query_keys", then_insert)
    rows = rows_of(await client.get(EXPORT))
    assert len(rows) == 6 and "Late" not in [row[1] for row in rows]
    assert (await client.get(EXPORT)).status_code == 303


async def test_the_cap_is_written_as_the_list_writes_row_counts(make_logged_in, books):
    from devadmin.web.views_list import row_count

    client = make_logged_in(max_export_rows=1)
    page = await client.get((await client.get(EXPORT)).headers["location"])
    assert f"it would have more than {row_count(1, None)}." in page.text
    assert row_count(1, None) == "1 row" and row_count(100_000, None) == "100000 rows"


async def test_export_false_hides_the_control_and_the_route(make_logged_in, books):
    client = make_logged_in(overrides={"models.Book": NoExportBookAdmin})
    page = await client.get(LIST)
    assert page.status_code == 200 and export_link(page.text) is None and "export.csv" not in page.text
    response = await client.get(EXPORT)
    assert response.status_code == 404 and "This page does not exist." in response.text


async def test_a_model_the_user_cannot_view_is_404(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": HiddenBookAdmin})
    assert (await client.get(LIST)).status_code == 404
    assert (await client.get(EXPORT)).status_code == 404
    assert (await client.get("/dev-admin/m/models.Nope/export.csv")).status_code == 404
    assert await adapter.history.recent(0, 10) == []


async def test_signed_out_gets_the_answer_the_list_gives(client, books, adapter):
    listing = await client.get(LIST)
    response = await client.get(EXPORT, params={"q": "war"})
    assert response.status_code == listing.status_code == 303
    assert response.headers["location"] == "/dev-admin/login?next=%2Fdev-admin%2Fm%2Fmodels.Book%2Fexport.csv%3Fq%3Dwar"
    assert b"War" not in response.content
    assert await adapter.history.recent(0, 10) == []


async def test_only_get_is_allowed(logged_in, books):
    from tests.conftest import post_form

    response = await post_form(logged_in, EXPORT, {})
    assert response.status_code == 405 and response.headers["allow"] == "GET"


async def test_the_page_parameter_is_ignored(logged_in, books):
    for page in ("2", "999999999", "x", "-1"):
        assert len(rows_of(await logged_in.get(EXPORT, params={"p": page}))) == 6


async def test_an_excluded_model_is_404(make_logged_in, db, adapter):
    client = make_logged_in(exclude_models=["models.Review"])
    assert (await client.get("/dev-admin/m/models.Review/")).status_code == 404
    assert (await client.get("/dev-admin/m/models.Review/export.csv")).status_code == 404
    assert await adapter.history.recent(0, 10) == []


async def test_an_address_outside_allowed_ips_is_refused_like_the_list(make_logged_in, books, adapter):
    client = make_logged_in(allowed_ips=["10.0.0.0/8"], client_ip=lambda request: "8.8.8.8")
    listing = await client.get(LIST)
    response = await client.get(EXPORT)
    assert response.status_code == listing.status_code == 403
    assert response.text == listing.text and "text/csv" not in response.headers["content-type"]
    assert await adapter.history.recent(0, 10) == []


@pytest.mark.parametrize("site", ["cross-site", "same-site", "Cross-Site", "bogus"])
async def test_a_request_from_another_site_is_refused(logged_in, books, adapter, site):
    response = await logged_in.get(EXPORT, headers={"sec-fetch-site": site})
    assert response.status_code == 403 and "You are not allowed to do this." in response.text
    assert "text/html" in response.headers["content-type"]
    assert await adapter.history.recent(0, 10) == []


@pytest.mark.parametrize("site", ["same-origin", "none", None])
async def test_a_request_from_the_panel_or_typed_in_is_accepted(logged_in, books, site):
    headers = {} if site is None else {"sec-fetch-site": site}
    assert len(rows_of(await logged_in.get(EXPORT, headers=headers))) == 6


async def test_bad_parameters_are_refused_as_on_the_list(logged_in, books, adapter):
    for params in ({"author__name": "x"}, {"o": "9"}, {"status": "gone"}):
        assert (await logged_in.get(EXPORT, params=params)).status_code == 400
    assert (await logged_in.get(f"{EXPORT}?q=a&q=b")).status_code == 400
    assert await adapter.history.recent(0, 10) == []


async def test_an_export_is_recorded_once_when_it_starts(logged_in, books, adapter, superuser):
    params = {"q": "a", "status": "published", "o": "2"}
    rows = rows_of(await logged_in.get(EXPORT, params=params))
    [entry] = await adapter.history.recent(0, 10)
    assert entry.kind == "export" and entry.source == "panel" and entry.changes == []
    assert entry.actor_repr == "root@b.uz" and entry.summary == ""
    action = await DevadminAction.get(id=entry.action_id)
    assert action.actor_id == str(superuser.id)
    assert action.meta == {
        "model": "models.Book",
        "state": "started",
        "rows": len(rows) - 1,
        "query": [["q", "a"], ["status", "published"], ["o", "2"]],
    }
    [shown] = entries_of(await logged_in.get("/dev-admin/history"))
    assert shown["entry-summary"] == "Export of 3 rows of Books started (q=a&status=published&o=2)"


async def test_the_shown_query_is_sanitised_and_the_stored_one_exact(make_logged_in, db, adapter):
    await Author.create(name="x")
    admin = type("SearchAuthorAdmin", (ModelAdmin,), {"search_fields": ["name"]})
    client = make_logged_in(overrides={"models.Author": admin})
    text = "\u041b\u0435\u0432\u202e\u2028x"
    rows = rows_of(await client.get("/dev-admin/m/models.Author/export.csv", params={"q": text}))
    assert rows[1:] == []
    [entry] = await adapter.history.recent(0, 10)
    action = await DevadminAction.get(id=entry.action_id)
    assert action.meta["query"] == [["q", text]]
    [shown] = entries_of(await client.get("/dev-admin/history"))
    assert shown["entry-summary"] == "Export of 0 rows of Authors started (q=\u041b\u0435\u0432\ufffd\ufffdx)"


async def test_one_row_is_one_row(logged_in, books):
    rows_of(await logged_in.get(EXPORT, params={"q": "idiot"}))
    [shown] = entries_of(await logged_in.get("/dev-admin/history"))
    assert shown["entry-summary"] == "Export of 1 row of Books started (q=idiot)"


async def test_the_export_shows_under_recent_actions(logged_in, books):
    rows_of(await logged_in.get(EXPORT, params={"status": "draft"}))
    [entry] = entries_of(await logged_in.get("/dev-admin/history"))
    assert entry["entry-kind"] == "export" and entry["entry-actor"] == "root@b.uz"
    assert entry["entry-summary"] == "Export of 2 rows of Books started (status=draft)" and entry["lines"] == []
    assert 'class="entry-kind kind-export"' in (await logged_in.get("/dev-admin/history")).text
    home = (await logged_in.get("/dev-admin/")).text
    assert '<li class="recent-item kind-export">' in home
    assert '<p class="recent-line op-export"><span>Export of 2 rows of Books started (status=draft)</span></p>' in home


@pytest.mark.parametrize("hide", [
    {"overrides": {"models.Book": HiddenBookAdmin}},
    {"overrides": {}, "exclude_models": ["models.Book", "models.Review"]},
])
async def test_a_viewer_who_cannot_view_the_model_sees_only_that_an_export_started(make_logged_in, books, hide):
    exporter = make_logged_in()
    rows_of(await exporter.get(EXPORT, params={"q": "+998901234567", "status": "draft"}))
    viewer = make_logged_in(**hide)
    page = await viewer.get("/dev-admin/history")
    [entry] = entries_of(page)
    assert entry["entry-kind"] == "export" and entry["entry-summary"] == "Export of models.Book started"
    home = (await viewer.get("/dev-admin/")).text
    assert '<p class="recent-line op-export"><span>Export of models.Book started</span></p>' in home
    for text in (page.text, home):
        assert "998901234567" not in text and "draft" not in text and "0 rows" not in text
    [own] = entries_of(await exporter.get("/dev-admin/history"))
    assert own["entry-summary"] == "Export of 0 rows of Books started (q=+998901234567&status=draft)"


async def test_stored_meta_that_is_not_understood_shows_no_details(logged_in, adapter):
    from devadmin.history.records import ActionRecord

    for meta in ({}, {"model": 5}, {"model": "models.Book", "rows": "x", "query": "q=1"}, {"model": "gone.Model"}):
        action = ActionRecord(
            actor_id=None, actor_repr="system", kind="export", summary="", source="panel", ip=None, meta=meta
        )
        await adapter.history.insert(action, [])
    entries = entries_of(await logged_in.get("/dev-admin/history"))
    assert [entry["entry-summary"] for entry in entries] == [
        "Export of gone.Model started",
        "Export of Books started",
        "Export started",
        "Export started",
    ]


async def test_an_export_entry_written_by_host_code_keeps_its_summary(logged_in, adapter):
    from devadmin.history.records import ActionRecord

    action = ActionRecord(
        actor_id=None, actor_repr="system", kind="export", summary="Nightly dump", source="code", ip=None, meta={}
    )
    await adapter.history.insert(action, [])
    [entry] = entries_of(await logged_in.get("/dev-admin/history"))
    assert entry["entry-summary"] == "Nightly dump"


async def test_a_custom_plural_label_names_the_file_and_the_record(make_logged_in, books, adapter):
    client = make_logged_in(overrides={"models.Book": LabelledBookAdmin})
    response = await client.get(EXPORT)
    assert re.fullmatch(
        r'attachment; filename="kitob-turlari-\d{8}-\d{6}\.csv"', response.headers["content-disposition"]
    )
    [entry] = entries_of(await client.get("/dev-admin/history"))
    assert entry["entry-summary"] == "Export of 5 rows of Kitob turlari started"
    cyrillic = make_logged_in(overrides={"models.Book": CyrillicBookAdmin})
    named = await cyrillic.get(EXPORT)
    assert re.fullmatch(r'attachment; filename="book-\d{8}-\d{6}\.csv"', named.headers["content-disposition"])


async def _fail_on_third_batch(call):
    if call == 3:
        raise RuntimeError("password=hunter2 in the driver message")


async def test_a_failure_mid_stream_is_logged_recorded_and_cuts_the_download(
    logged_in, books, monkeypatch, caplog, adapter
):
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    spy_queries(monkeypatch, logged_in.devadmin.adapter, _fail_on_third_batch)
    chunks = []
    with caplog.at_level(logging.ERROR, logger="devadmin"), pytest.raises(ExportFailed) as caught:
        async with logged_in.stream("GET", EXPORT, params={"status": "", "o": "2"}) as response:
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)
    assert "hunter2" not in str(caught.value)
    assert b"hunter2" not in b"".join(chunks)
    logged = [record for record in caplog.records if "export of models.Book failed" in record.getMessage()]
    assert len(logged) == 1 and logged[0].exc_info is not None
    failed, started = await adapter.history.recent(0, 10)
    assert failed.kind == started.kind == "export" and failed.summary == started.summary == ""
    action = await DevadminAction.get(id=failed.action_id)
    assert action.meta == {"model": "models.Book", "state": "failed", "rows": 5, "sent": 4, "query": [["o", "2"]]}
    shown = entries_of(await logged_in.get("/dev-admin/history"))
    assert [entry["entry-summary"] for entry in shown] == [
        "Export of Books failed after 4 of 5 rows (o=2)",
        "Export of 5 rows of Books started (o=2)",
    ]


async def test_a_failed_export_is_redacted_for_a_viewer_who_cannot_view_the_model(
    make_logged_in, books, monkeypatch
):
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 1)
    exporter = make_logged_in()
    spy_queries(monkeypatch, exporter.devadmin.adapter, _fail_on_third_batch)
    with pytest.raises(ExportFailed):
        await exporter.get(EXPORT, params={"q": "a", "status": "published"})
    viewer = make_logged_in(overrides={"models.Book": HiddenBookAdmin})
    page = await viewer.get("/dev-admin/history")
    assert [entry["entry-summary"] for entry in entries_of(page)] == [
        "Export of models.Book failed", "Export of models.Book started"
    ]
    assert "published" not in page.text and "q=" not in page.text and "rows" not in page.text
    [failed, _] = entries_of(await exporter.get("/dev-admin/history"))
    assert failed["entry-summary"] == "Export of Books failed after 2 of 3 rows (q=a&status=published)"


async def test_a_failure_that_cannot_be_recorded_is_logged_and_still_cuts_the_download(
    logged_in, books, monkeypatch, caplog, adapter
):
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    spy_queries(monkeypatch, logged_in.devadmin.adapter, _fail_on_third_batch)
    store = type(adapter.history)
    original_insert = store.insert
    inserts = []

    async def insert_once(self, action, changes):
        inserts.append(action.meta.get("state"))
        if len(inserts) > 1:
            raise RuntimeError("history is down")
        return await original_insert(self, action, changes)

    monkeypatch.setattr(store, "insert", insert_once)
    with caplog.at_level(logging.ERROR, logger="devadmin"), pytest.raises(ExportFailed):
        await logged_in.get(EXPORT)
    assert inserts == ["started", "failed"]
    assert any("could not record the failed export of models.Book" in r.getMessage() for r in caplog.records)


async def test_a_client_that_goes_away_records_nothing_more(logged_in, books, monkeypatch, caplog, adapter):
    from devadmin.auth import SESSION_COOKIE

    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    released = asyncio.Event()

    async def stall(call):
        if call == 2:
            await asyncio.sleep(30)

    spy_queries(monkeypatch, logged_in.devadmin.adapter, stall)
    received = []
    sent = []

    async def receive():
        received.append(1)
        if len(received) == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await released.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body"):
            released.set()

    cookie = f"{SESSION_COOKIE}={logged_in.cookies.get(SESSION_COOKIE)}".encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": EXPORT,
        "raw_path": EXPORT.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver"), (b"cookie", cookie)],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }
    with caplog.at_level(logging.ERROR, logger="devadmin"):
        await asyncio.wait_for(logged_in.asgi_app(scope, receive, send), 5)
    assert sent[0]["status"] == 200 and sent[1]["body"].startswith(BOM)
    assert not any(m["type"] == "http.response.body" and not m.get("more_body", False) for m in sent)
    [entry] = await adapter.history.recent(0, 10)
    assert (await DevadminAction.get(id=entry.action_id)).meta["state"] == "started"
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


async def test_the_page_and_stylesheet_have_no_inline_styles_or_scripts(logged_in, books):
    page = (await logged_in.get(LIST)).text
    assert " style=" not in page and "<script>" not in page
    css = (await logged_in.get("/dev-admin/static/devadmin.css")).text
    assert "icons/download.svg" in css and ".button.export" in css and ".entry-kind.kind-export" in css
    icon = await logged_in.get("/dev-admin/static/icons/download.svg")
    assert icon.status_code == 200 and icon.text.startswith("<svg")


async def test_a_logged_in_export_through_the_login_form(client, superuser, books):
    await login(client, "root@b.uz", "pw")
    assert len(rows_of(await client.get(EXPORT))) == 6


class ExtremeBookAdmin(ModelAdmin):
    list_display = ["title", "latest", "earliest"]

    def latest(self, obj):
        return datetime.max.replace(tzinfo=UTC)

    def earliest(self, obj):
        return datetime.min.replace(tzinfo=UTC)


@pytest.mark.parametrize("zone, latest, earliest", [
    ("Asia/Tashkent", "9999-12-31T23:59:59.999999+00:00", "0001-01-01T04:37:11+04:37:11"),
    ("America/New_York", "9999-12-31T18:59:59.999999-05:00", "0001-01-01T00:00:00+00:00"),
])
async def test_a_date_time_the_zone_cannot_hold_is_exported_in_utc(make_logged_in, books, caplog, zone, latest, earliest):
    client = make_logged_in(overrides={"models.Book": ExtremeBookAdmin}, timezone=zone)
    rows = rows_of(await client.get(EXPORT + "?o=1"))
    assert rows[1] == ["Anna Karenina", latest, earliest]
    assert "failed" not in caplog.text


async def test_a_row_moved_out_of_the_scope_after_the_keys_are_read_is_left_out(
    make_logged_in, books, monkeypatch
):
    client = make_logged_in(overrides={"models.Book": PublishedOnlyBookAdmin})
    adapter = client.devadmin.adapter
    original_keys = type(adapter).query_keys
    moved = books[0]

    async def then_unpublish(self, model, query, limit):
        keys = await original_keys(self, model, query, limit)
        assert moved.id in keys
        await Book.filter(id=moved.id).update(status=Status.draft)
        return keys

    monkeypatch.setattr(type(adapter), "query_keys", then_unpublish)
    rows = rows_of(await client.get(EXPORT, params={"o": "2"}))
    assert [row[1] for row in rows[1:]] == ["Anna Karenina", "Crime and Punishment"]


async def test_non_integer_keys_keep_the_list_order_across_batches(make_kinds_logged_in, monkeypatch):
    monkeypatch.setattr(export_module, "EXPORT_BATCH", 2)
    for code in ["e", "b", "d", "a", "c"]:
        await Gadget.create(code=f"g-{code}")
        await CharKey.create(code=f"k-{code}")
    gadgets = type("GadgetAdmin", (ModelAdmin,), {"list_display": ["code", "id"]})
    keys = type("CharKeyAdmin", (ModelAdmin,), {"list_display": ["code"]})
    client = make_kinds_logged_in(overrides={"kinds.Gadget": gadgets, "kinds.CharKey": keys})
    for key, params, expected in [
        ("kinds.Gadget", {"o": "1"}, ["g-a", "g-b", "g-c", "g-d", "g-e"]),
        ("kinds.Gadget", {"o": "-1"}, ["g-e", "g-d", "g-c", "g-b", "g-a"]),
        ("kinds.CharKey", {}, ["k-e", "k-d", "k-c", "k-b", "k-a"]),
        ("kinds.CharKey", {"o": "1"}, ["k-a", "k-b", "k-c", "k-d", "k-e"]),
    ]:
        rows = rows_of(await client.get(f"/dev-admin/m/{key}/export.csv", params=params))
        assert [row[0] for row in rows[1:]] == expected
        listed = selected_keys((await client.get(f"/dev-admin/m/{key}/", params=params)).text)
        assert [row[-1] for row in rows[1:]] == listed


class LongLookupFilter(SimpleFilter):
    title = "Long"
    parameter = "long"

    def lookups(self, request):
        return [("x" * 2000, "Long value")]

    def filters(self, value):
        return []


async def test_the_stored_query_is_bounded(make_logged_in, books, adapter):
    admin = type("LongFilterBookAdmin", (BookAdmin,), {"list_filter": ["status", LongLookupFilter]})
    client = make_logged_in(overrides={"models.Book": admin})
    rows_of(await client.get(EXPORT, params={"long": "x" * 2000, "q": "a"}))
    [entry] = await adapter.history.recent(0, 10)
    query = (await DevadminAction.get(id=entry.action_id)).meta["query"]
    assert query == [["long", "x" * 499 + "\u2026"], ["q", "a"]]


def test_stored_query_keeps_at_most_fifty_pairs_of_bounded_text():
    from devadmin.web.views_export import stored_query

    params = {f"p{index}": "v" * (600 if index == 0 else 1) for index in range(80)}
    params["n" * 700] = "v"
    stored = stored_query(params)
    assert len(stored) == 50 and stored[1] == ["p1", "v"]
    assert stored[0] == ["p0", "v" * 499 + "\u2026"]
    assert all(len(name) <= 500 and len(value) <= 500 for name, value in stored)
