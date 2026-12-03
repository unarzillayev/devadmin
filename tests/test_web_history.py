import asyncio
import inspect
import re
from datetime import UTC, datetime
from html import unescape
from html.parser import HTMLParser
from urllib.parse import quote

import pytest
from tortoise.backends.base.client import BaseDBAsyncClient

from devadmin import ModelAdmin
from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.adapters.tortoise.models import DevadminAction
from devadmin.history.records import ActionRecord, ChangeRecord
from devadmin.history.render import DiffRow, printable_line, printable_text, render_change
from tests.app.admin import BookAdmin, BookAdminWithPublish
from tests.app.kinds import CharKey, Gadget
from tests.app.models import Author, Book, Publisher
from tests.conftest import form_of, login, post_form

BOOK = "/dev-admin/m/models.Book"
AUTHOR = "/dev-admin/m/models.Author"
CHARKEY = "/dev-admin/m/kinds.CharKey"
RECENT = "/dev-admin/history"
SECURITY_HEADERS = {
    "cache-control": "no-store",
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
    "content-security-policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
}
_WRITES = re.compile(r"\s*(INSERT|UPDATE|DELETE)\b", re.IGNORECASE)


def _info(name: str, kind: FieldType, label: str | None = None) -> FieldInfo:
    return FieldInfo(
        name=name,
        label=label or name.replace("_", " ").capitalize(),
        type=kind,
        nullable=True,
        pk=name == "id",
        unique=False,
        editable=True,
        max_length=None,
        choices=None,
        has_default=False,
        relation=None,
        column=name,
    )


def _change(op="update", changes=None, snapshot=None, field_labels=None, model_key="models.Book", pk="1"):
    return ChangeRecord(
        model_key=model_key,
        object_pk=pk,
        object_repr="Old",
        op=op,
        changes={} if changes is None else changes,
        snapshot={} if snapshot is None else snapshot,
        field_labels={} if field_labels is None else field_labels,
    )


BOOK_FIELDS = [
    _info("id", FieldType.INT, "Id"),
    _info("title", FieldType.STR),
    _info("isbn", FieldType.STR, "Isbn"),
    _info("price", FieldType.DECIMAL),
    _info("status", FieldType.ENUM),
    _info("published_on", FieldType.DATE),
    _info("meta", FieldType.JSON),
    _info("author", FieldType.FK),
]


@pytest.fixture
def book_fields_without_isbn():
    return [field for field in BOOK_FIELDS if field.name != "isbn"]


@pytest.fixture
def change_touching_isbn():
    return _change(
        changes={"isbn": {"old": "1", "new": "2"}},
        snapshot={"isbn": "2"},
        field_labels={"isbn": {"label": "Isbn", "type": "str"}},
    )


@pytest.fixture
def account_fields():
    return [
        _info("id", FieldType.INT, "Id"),
        _info("email", FieldType.STR),
        _info("password_hash", FieldType.STR),
        _info("is_superuser", FieldType.BOOL),
        _info("is_active", FieldType.BOOL),
        _info("api_token", FieldType.STR),
    ]


@pytest.fixture
def sensitive_change():
    return _change(
        model_key="models.Account",
        changes={"password_hash": {"changed": True}},
        snapshot={"password_hash": {"sensitive": True}},
        field_labels={"password_hash": {"label": "Password hash", "type": "str", "sensitive": True}},
    )


class _Entries(HTMLParser):
    HEAD = ("entry-date", "entry-actor", "entry-kind", "entry-source", "entry-summary")

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[dict] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._head: str | None = None
        self._buffer: list[str] = []
        self._line: dict | None = None

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        classes = (values.get("class") or "").split()
        if tag == "article" and "entry" in classes:
            self.entries.append({"rows": [], "lines": [], "notes": []})
            return
        if not self.entries:
            return
        entry = self.entries[-1]
        if tag == "tr" and "diff-row" in classes:
            self._row = []
            entry["rows"].append(self._row)
        elif tag in ("th", "td") and self._row is not None:
            self._cell = []
        elif tag == "li" and "change-line" in classes:
            self._line = {"text": [], "link": None}
            entry["lines"].append(self._line)
        elif tag == "a" and self._line is not None:
            self._line["link"] = values.get("href")
        elif tag == "time" and "entry-date" in classes:
            entry["datetime"] = values.get("datetime")
            self._head, self._buffer = "entry-date", []
        else:
            for name in self.HEAD:
                if name in classes:
                    self._head, self._buffer = name, []
            if "entry-note" in classes:
                self._head, self._buffer = "entry-note", []
            if "change-more" in classes:
                self._head, self._buffer = "change-more", []

    def handle_endtag(self, tag):
        if tag in ("th", "td") and self._cell is not None and self._row is not None:
            self._row.append("".join(self._cell).strip())
            self._cell = None
        elif tag == "tr":
            self._row = None
        elif tag == "li" and self._line is not None:
            self._line["text"] = " ".join("".join(self._line["text"]).split())
            self._line = None
        elif self._head is not None and tag in ("span", "time", "p", "li"):
            text = "".join(self._buffer).strip()
            if self._head == "entry-note":
                self.entries[-1]["notes"].append(text)
            else:
                self.entries[-1][self._head] = text
            self._head = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)
        if self._line is not None:
            self._line["text"].append(data)
        if self._head is not None:
            self._buffer.append(data)


def entries_of(page) -> list[dict]:
    reader = _Entries()
    reader.feed(page.text)
    return reader.entries


def _rows(entry) -> dict[str, list[str]]:
    return {row[0]: row[1:] for row in entry["rows"]}


async def _insert(adapter, changes, summary="", kind="custom", source="code", actor_repr="system"):
    action = ActionRecord(
        actor_id=None, actor_repr=actor_repr, kind=kind, summary=summary, source=source, ip=None, meta={}
    )
    return await adapter.history.insert(action, changes)


def _stored(model_key, pk, repr="Thing", changes=None, op="update"):
    return ChangeRecord(
        model_key=model_key,
        object_pk=str(pk),
        object_repr=repr,
        op=op,
        changes={"title": {"old": "a", "new": "b"}} if changes is None else changes,
        snapshot={"title": "b"},
        field_labels={"title": {"label": "Title", "type": "str"}},
    )


@pytest.fixture
def sql_statements(monkeypatch):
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


# The brief's tests


async def test_object_history_shows_old_and_new(logged_in, book):
    await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "title": "New"})
    page = await logged_in.get(f"/dev-admin/m/models.Book/{book.id}/history")
    assert "Old" in page.text and "New" in page.text and "root@b.uz" in page.text and "update" in page.text


async def test_history_of_a_deleted_object_is_still_readable(logged_in, book):
    await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/delete", {})
    page = await logged_in.get(f"/dev-admin/m/models.Book/{book.id}/history")
    assert page.status_code == 200 and "delete" in page.text and book.title in page.text


def test_removed_field_is_marked(book_fields_without_isbn, change_touching_isbn):
    rows = render_change(change_touching_isbn, book_fields_without_isbn)
    assert rows[0].label == "Isbn" and rows[0].removed


def test_sensitive_change_has_no_values(account_fields, sensitive_change):
    row = render_change(sensitive_change, account_fields)[0]
    assert row.sensitive and row.old == "" and row.new == ""


async def test_recent_actions_links_to_objects(logged_in, book):
    await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "title": "New"})
    page = await logged_in.get("/dev-admin/history")
    assert f"/dev-admin/m/models.Book/{book.id}/history" in page.text


async def test_markup_in_data_is_escaped_everywhere(logged_in, author):
    evil = "<script>alert(1)</script>"
    book = await Book.create(title=evil, isbn="x", price=1, status="draft", author=author)
    await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", {**form_of(book), "isbn": "y"})
    urls = ["/dev-admin/m/models.Book/", f"/dev-admin/m/models.Book/{book.id}/", f"/dev-admin/m/models.Book/{book.id}/delete",
            f"/dev-admin/m/models.Book/{book.id}/history", "/dev-admin/history"]
    for url in urls:
        text = (await logged_in.get(url)).text
        assert evil not in text and "&lt;script&gt;" in text
    author.name = evil
    await author.save()
    payload = (await logged_in.get("/dev-admin/m/models.Book/autocomplete?field=author&q=")).json()
    assert payload["results"][0]["text"] == evil


# Rendering a stored change


def test_update_rows_follow_the_current_field_order_then_removed_fields_in_stored_order():
    change = _change(
        changes={
            "gone_b": {"old": 1, "new": 2},
            "price": {"old": "1.00", "new": "2.00"},
            "gone_a": {"old": "x", "new": "y"},
            "title": {"old": "Old", "new": "New"},
        },
        field_labels={
            "gone_b": {"label": "Gone B", "type": "int"},
            "price": {"label": "Price", "type": "decimal"},
            "gone_a": {"label": "Gone A", "type": "str"},
            "title": {"label": "Title", "type": "str"},
        },
    )
    rows = render_change(change, BOOK_FIELDS)
    assert [(row.label, row.old, row.new, row.removed) for row in rows] == [
        ("Title", "Old", "New", False),
        ("Price", "1.00", "2.00", False),
        ("Gone B", "1", "2", True),
        ("Gone A", "x", "y", True),
    ]


def test_labels_come_from_the_stored_record_not_the_current_model():
    change = _change(changes={"title": {"old": "a", "new": "b"}}, field_labels={"title": {"label": "Name then", "type": "str"}})
    assert render_change(change, BOOK_FIELDS)[0].label == "Name then"


def test_create_rows_show_a_dash_as_the_old_value():
    change = _change(
        op="create",
        changes={"title": {"old": None, "new": "T"}, "status": {"old": None, "new": {"value": "draft", "label": "draft"}}},
        field_labels={"title": {"label": "Title", "type": "str"}, "status": {"label": "Status", "type": "enum"}},
    )
    rows = render_change(change, BOOK_FIELDS)
    assert [(row.label, row.old, row.new) for row in rows] == [("Title", "-", "T"), ("Status", "-", "draft")]


def test_delete_renders_the_whole_snapshot():
    change = _change(
        op="delete",
        snapshot={
            "id": 3,
            "title": "Old",
            "price": "1.00",
            "status": {"value": "draft", "label": "draft"},
            "meta": None,
            "author": {"pk": 1, "repr": "Leo"},
            "legacy": "kept",
        },
        field_labels={
            "id": {"label": "Id", "type": "int"},
            "title": {"label": "Title", "type": "str"},
            "price": {"label": "Price", "type": "decimal"},
            "status": {"label": "Status", "type": "enum"},
            "meta": {"label": "Meta", "type": "json"},
            "author": {"label": "Author", "type": "fk"},
            "legacy": {"label": "Legacy", "type": "str"},
        },
    )
    rows = render_change(change, BOOK_FIELDS)
    assert [(row.label, row.old, row.new, row.removed) for row in rows] == [
        ("Id", "3", "-", False),
        ("Title", "Old", "-", False),
        ("Price", "1.00", "-", False),
        ("Status", "draft", "-", False),
        ("Meta", "-", "-", False),
        ("Author", "Leo (#1)", "-", False),
        ("Legacy", "kept", "-", True),
    ]


@pytest.mark.parametrize(
    ("kind", "value", "shown"),
    [
        ("str", None, "-"),
        ("fk", {"pk": 7, "repr": "Leo Tolstoy"}, "Leo Tolstoy (#7)"),
        ("fk", {"pk": "a/b", "repr": None}, "#a/b"),
        ("fk", {"pk": 7}, "#7"),
        ("enum", {"value": 2, "label": "high"}, "high"),
        ("unsupported", {"bytes": 12}, "12 bytes"),
        ("json", {"b": [1, 2], "a": "ж"}, '{\n  "a": "ж",\n  "b": [\n    1,\n    2\n  ]\n}'),
        ("json", {"pk": 1, "repr": "x"}, '{\n  "pk": 1,\n  "repr": "x"\n}'),
        ("json", {"value": 1, "label": "x"}, '{\n  "label": "x",\n  "value": 1\n}'),
        ("json", {"bytes": 3}, '{\n  "bytes": 3\n}'),
        ("json", "text", '"text"'),
        ("bool", True, "yes"),
        ("bool", False, "no"),
        ("int", 42, "42"),
        ("float", 1.5, "1.5"),
        ("decimal", "9.90", "9.90"),
        ("date", "1869-01-01", "1869-01-01"),
        ("datetime", "2026-12-01T14:02:00+00:00", "2026-12-01T14:02:00+00:00"),
        ("str", "plain", "plain"),
        ("str", [1, "a"], '[1, "a"]'),
        ("str", {"pk": 1, "repr": "x"}, '{"pk": 1, "repr": "x"}'),
        ("int", {"value": 1, "label": "x"}, '{"label": "x", "value": 1}'),
    ],
)
def test_each_stored_shape_has_a_display_text(kind, value, shown):
    change = _change(changes={"field": {"old": value, "new": None}}, field_labels={"field": {"label": "Field", "type": kind}})
    [row] = render_change(change, [_info("field", FieldType.STR)])
    assert row.old == shown and row.new == "-" and not row.sensitive


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ({"pk": 7, "repr": "Leo"}, "Leo (#7)"),
        ({"pk": 7, "repr": None}, "#7"),
        ({"value": "draft", "label": "Draft"}, "Draft"),
        ({"bytes": 3}, "3 bytes"),
        (True, "yes"),
        ("text", "text"),
    ],
)
def test_missing_field_labels_fall_back_to_the_name_and_the_shape(value, shown):
    change = _change(changes={"legacy_field": {"old": value, "new": "x"}})
    [row] = render_change(change, BOOK_FIELDS)
    assert (row.label, row.old, row.new, row.removed) == ("legacy_field", shown, "x", True)


def test_sensitive_values_are_never_shown_in_changes_or_snapshots(account_fields):
    labels = {"password_hash": {"label": "Password hash", "type": "str", "sensitive": True}}
    update = _change(changes={"password_hash": {"changed": True}}, field_labels=labels)
    created = _change(op="create", changes={"password_hash": {"changed": True}})
    deleted = _change(
        op="delete",
        snapshot={"password_hash": {"sensitive": True}, "email": "a@b.uz"},
        field_labels={**labels, "email": {"label": "Email", "type": "str"}},
    )
    marked_only_by_label = _change(changes={"password_hash": {"old": "pbkdf2$OLD", "new": "pbkdf2$NEW"}}, field_labels=labels)
    for change in (update, created, marked_only_by_label):
        [row] = render_change(change, account_fields)
        assert row.sensitive and row.old == "" and row.new == ""
    rows = render_change(deleted, account_fields)
    assert [(row.label, row.sensitive, row.old) for row in rows] == [("Email", False, "a@b.uz"), ("Password hash", True, "")]


def test_json_content_that_looks_masked_is_shown_as_json():
    change = _change(
        op="delete",
        snapshot={"meta": {"sensitive": True}},
        field_labels={"meta": {"label": "Meta", "type": "json"}},
    )
    [row] = render_change(change, BOOK_FIELDS)
    assert not row.sensitive and row.old == '{\n  "sensitive": true\n}'


def test_values_are_not_truncated_and_keep_their_lines():
    long_text = "line one\nline two\t" + "x" * 5000
    change = _change(changes={"bio": {"old": None, "new": long_text}}, field_labels={"bio": {"label": "Bio", "type": "text"}})
    assert render_change(change, [_info("bio", FieldType.TEXT)])[0].new == long_text


def test_control_characters_become_a_visible_placeholder():
    change = _change(
        changes={"bio": {"old": "a\x1b[31mred\x00", "new": "two\nlines"}, "author": {"old": None, "new": {"pk": 1, "repr": "Evil\nRepr"}}},
        field_labels={"bio": {"label": "Bio\r\nlabel", "type": "text"}, "author": {"label": "Author", "type": "fk"}},
    )
    rows = {row.label: row for row in render_change(change, [_info("bio", FieldType.TEXT), _info("author", FieldType.FK)])}
    assert set(rows) == {"Bio\ufffd\ufffdlabel", "Author"}
    assert rows["Bio\ufffd\ufffdlabel"].old == "a\ufffd[31mred\ufffd" and rows["Bio\ufffd\ufffdlabel"].new == "two\nlines"
    assert rows["Author"].new == "Evil\ufffdRepr (#1)"


def _deep(depth):
    value: list = []
    for _ in range(depth):
        value = [value]
    return value


GARBAGE = [
    _change(changes=[1, 2, 3]),
    _change(changes={"title": [1, 2]}),
    _change(changes={"title": "just a string"}),
    _change(changes={"title": {"old": {"pk": 1}}}),
    _change(changes={"title": {"new": 5}}, field_labels={"title": "not a dict"}),
    _change(changes={"title": {"old": 1, "new": 2}}, field_labels={"title": {"label": 5, "type": ["fk"]}}),
    _change(changes={"title": {"old": {"pk": [1], "repr": {"x": 1}}, "new": None}}, field_labels={"title": {"type": "fk"}}),
    _change(changes={"title": {"old": {"value": 1}, "new": {"bytes": "many"}}}, field_labels={"title": {"type": "enum"}}),
    _change(changes={"title": {"old": _deep(5000), "new": None}}),
    _change(changes={"title": {"old": _deep(5000), "new": None}}, field_labels={"title": {"label": "T", "type": "json"}}),
    _change(changes={"title": {"old": 10**5000, "new": float("nan")}}),
    _change(changes={"title": {"old": {1: "int key", "a": 2}, "new": None}}, field_labels={"title": {"type": "json"}}),
    _change(changes={3: {"old": 1, "new": 2}}),
    _change(op="delete", snapshot=["a"]),
    _change(op="bogus", snapshot={"a": 1}),
    _change(op=None, changes={"title": {"old": object(), "new": b"raw"}}),
    ChangeRecord("models.Book", "1", "x", "delete", None, None, None),
    ChangeRecord("models.Book", "1", "x", "update", None, None, None),
    ChangeRecord(None, None, None, None, "changes", 5, [1]),
]


@pytest.mark.parametrize("change", GARBAGE)
def test_garbage_never_raises(change):
    rows = render_change(change, BOOK_FIELDS)
    assert isinstance(rows, list)
    for row in rows:
        assert isinstance(row, DiffRow)
        assert all(isinstance(value, str) for value in (row.label, row.old, row.new))


# Object history page


async def test_edits_are_listed_newest_first_with_old_and_new(logged_in, book):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "Middle"})
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(await Book.get(id=book.id)), "title": "New"})
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200
    entries = entries_of(page)
    assert [_rows(entry)["Title"] for entry in entries] == [["Middle", "New"], ["Old", "Middle"]]
    assert [entry["entry-kind"] for entry in entries] == ["update", "update"]
    assert all(entry["entry-actor"] == "root@b.uz" and entry["entry-source"] == "panel" for entry in entries)
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d", entries[0]["entry-date"])
    assert entries[0]["datetime"].startswith(entries[0]["entry-date"].replace(" ", "T"))
    assert entries[0]["datetime"].endswith("+00:00")
    assert f'href="{BOOK}/{book.id}/"' in page.text and "no longer exists" not in page.text


async def test_create_entry_shows_a_dash_as_the_old_value(logged_in, author):
    data = {"title": "Fresh", "isbn": "9", "price": "2.50", "status": "draft", "author": str(author.id)}
    created = await post_form(logged_in, f"{BOOK}/add", data)
    assert created.status_code == 303
    book = await Book.get(isbn="9")
    [entry] = entries_of(await logged_in.get(f"{BOOK}/{book.id}/history"))
    rows = _rows(entry)
    assert entry["entry-kind"] == "create"
    assert rows["Title"] == ["-", "Fresh"] and rows["Status"] == ["-", "draft"]
    assert rows["Author"] == ["-", f"Leo Tolstoy (#{author.id})"]


async def test_delete_entry_shows_the_whole_snapshot(logged_in, book, author):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    await post_form(logged_in, f"{BOOK}/{book.id}/delete", {})
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert "This object no longer exists." in page.text and f'href="{BOOK}/{book.id}/"' not in page.text
    deleted, updated = entries_of(page)
    assert deleted["entry-kind"] == "delete" and updated["entry-kind"] == "update"
    rows = _rows(deleted)
    assert rows["Title"] == ["New"] and rows["Isbn"] == ["1"] and rows["Status"] == ["draft"]
    assert rows["Author"] == [f"Leo Tolstoy (#{author.id})"] and rows["Meta"] == ["-"]
    assert "Value before the delete" in page.text


async def test_cascaded_rows_keep_a_readable_history(logged_in, book, author):
    await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    [entry] = entries_of(page)
    assert entry["entry-kind"] == "delete" and _rows(entry)["Title"] == ["Old"]
    recent = entries_of(await logged_in.get(RECENT))[0]
    assert {line["link"] for line in recent["lines"]} == {f"{AUTHOR}/{author.id}/history", f"{BOOK}/{book.id}/history"}


async def test_object_without_history(logged_in, book):
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and "No history recorded." in page.text and entries_of(page) == []
    missing = await logged_in.get(f"{BOOK}/999/history")
    assert missing.status_code == 200 and "No history recorded." in missing.text
    assert "This object no longer exists." in missing.text


@pytest.mark.parametrize("pk", ["abc", "1.5", "%00", "9" * 30, "%E2%80%8B", "%201"])
async def test_unparsable_key_is_404(logged_in, book, pk):
    assert (await logged_in.get(f"{BOOK}/{pk}/history")).status_code == 404


async def test_unknown_or_hidden_models_are_404(make_logged_in, book):
    client = make_logged_in(overrides={"models.Book": NoViewBookAdmin}, exclude_models=["models.Publisher"])
    assert (await client.get(f"/dev-admin/m/models.Nope/{book.id}/history")).status_code == 404
    assert (await client.get("/dev-admin/m/models.Publisher/1/history")).status_code == 404
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == 404


class NoViewBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return False


class HiddenBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return obj is None or obj.title != "Hidden"

    def has_change_permission(self, request, obj=None):
        return obj is None or obj.title != "Hidden"


async def test_object_dependent_view_permission(make_logged_in, author, adapter):
    client = make_logged_in(overrides={"models.Book": HiddenBookAdmin})
    hidden = await Book.create(title="Hidden", isbn="h", price=1, status="draft", author=author)
    free = await Book.create(title="Free", isbn="f", price=1, status="draft", author=author)
    await _insert(adapter, [_stored("models.Book", hidden.id, "Hidden"), _stored("models.Book", free.id, "Free")])
    assert (await client.get(f"{BOOK}/{hidden.id}/history")).status_code == 404
    assert (await client.get(f"{BOOK}/{free.id}/history")).status_code == 200
    await Book.filter(id=free.id).delete()
    assert (await client.get(f"{BOOK}/{free.id}/history")).status_code == 404


class ScopedBookAdmin(BookAdmin):
    def get_queryset_filters(self, request):
        return []


async def test_history_of_a_deleted_row_is_404_when_view_permission_depends_on_the_object(
    make_logged_in, book, adapter
):
    client = make_logged_in(overrides={"models.Book": HiddenBookAdmin})
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    await Book.filter(id=book.id).delete()
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == 404


async def test_history_of_a_deleted_row_is_404_when_the_admin_scopes_its_rows(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": ScopedBookAdmin})
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == 200
    await Book.filter(id=book.id).delete()
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == 404
    assert (await client.get(f"{BOOK}/99999/history")).status_code == 404


async def test_history_of_a_deleted_row_stays_readable_for_a_plain_admin(logged_in, book, adapter):
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    await Book.filter(id=book.id).delete()
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and "This object no longer exists." in page.text and len(entries_of(page)) == 1


def _patch_load(monkeypatch, adapter, replacement):
    real_query = adapter.query

    async def patched(model, query, offset, limit):
        if model is Book:
            found = await replacement()
            return [] if found is None else [found]
        return await real_query(model, query, offset, limit)

    monkeypatch.setattr(adapter, "query", patched)


async def _raise_runtime_error():
    raise RuntimeError("database hiccup with secret detail")


async def _return_none():
    return None


async def _cancel():
    raise asyncio.CancelledError()


async def test_a_row_that_cannot_be_loaded_shows_a_neutral_line(logged_in, book, adapter, monkeypatch, caplog):
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    _patch_load(monkeypatch, adapter, _raise_runtime_error)
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and "This object could not be loaded." in page.text
    assert "no longer exists" not in page.text and f'href="{BOOK}/{book.id}/"' not in page.text
    assert len(entries_of(page)) == 1 and "History of book Stored" in page.text
    warnings = [record for record in caplog.records if record.name == "devadmin" and record.levelname == "WARNING"]
    assert [record.getMessage() for record in warnings] == [
        "could not load a models.Book row for its history page: RuntimeError"
    ]
    assert warnings[0].exc_info is None and "secret detail" not in caplog.text


async def test_a_row_that_cannot_be_loaded_is_404_when_view_permission_depends_on_the_object(
    make_logged_in, book, adapter, monkeypatch
):
    client = make_logged_in(overrides={"models.Book": HiddenBookAdmin})
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    _patch_load(monkeypatch, adapter, _raise_runtime_error)
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == 404


async def test_a_row_that_cannot_be_loaded_is_404_when_the_admin_scopes_its_rows(
    make_logged_in, book, adapter, monkeypatch
):
    client = make_logged_in(overrides={"models.Book": ScopedBookAdmin})
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    _patch_load(monkeypatch, adapter, _raise_runtime_error)
    assert (await client.get(f"{BOOK}/{book.id}/history")).status_code == 404


async def test_a_row_the_adapter_does_not_find_no_longer_exists(logged_in, book, adapter, monkeypatch):
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    _patch_load(monkeypatch, adapter, _return_none)
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and "This object no longer exists." in page.text
    assert "could not be loaded" not in page.text and len(entries_of(page)) == 1


async def test_cancellation_while_loading_the_row_is_never_caught(logged_in, book, adapter, monkeypatch):
    _patch_load(monkeypatch, adapter, _cancel)
    with pytest.raises(asyncio.CancelledError):
        await logged_in.get(f"{BOOK}/{book.id}/history")


class ChangeOnlyBookAdmin(BookAdmin):
    def has_view_permission(self, request, obj=None):
        return obj is None


async def test_change_permission_alone_admits_like_the_change_page(make_logged_in, book, adapter):
    client = make_logged_in(overrides={"models.Book": ChangeOnlyBookAdmin})
    await _insert(adapter, [_stored("models.Book", book.id, "Stored")])
    change = await client.get(f"{BOOK}/{book.id}/")
    assert change.status_code == 200 and f'href="{BOOK}/{book.id}/history"' in change.text
    page = await client.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and f'href="{BOOK}/{book.id}/"' in page.text and len(entries_of(page)) == 1


async def test_a_display_text_that_raises_falls_back_to_the_stored_one(logged_in, book, adapter, monkeypatch, caplog):
    await _insert(adapter, [_stored("models.Book", book.id, "Stored title")])

    def broken_str(self):
        raise ValueError("broken __str__")

    monkeypatch.setattr(Book, "__str__", broken_str)
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and "History of book Stored title" in page.text
    assert f'href="{BOOK}/{book.id}/"' in page.text and len(entries_of(page)) == 1
    assert "could not get the display text of a models.Book row: ValueError" in caplog.text


async def test_keys_are_normalised_like_the_stored_ones(logged_in, book):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    page = await logged_in.get(f"{BOOK}/{book.id:03d}/history")
    assert page.status_code == 200 and len(entries_of(page)) == 1


async def test_uuid_keys_in_upper_case_find_the_stored_lower_case_form(make_kinds_logged_in, adapter):
    client = make_kinds_logged_in()
    gadget = await Gadget.create(code="g1")
    await _insert(adapter, [_stored("kinds.Gadget", gadget.id, "Gadget")])
    page = await client.get(f"/dev-admin/m/kinds.Gadget/{str(gadget.id).upper()}/history")
    assert page.status_code == 200 and len(entries_of(page)) == 1
    assert f'href="/dev-admin/m/kinds.Gadget/{gadget.id}/"' in page.text


async def test_object_history_pages_by_50(logged_in, book, adapter):
    for number in range(1, 56):
        await _insert(adapter, [_stored("models.Book", book.id)], summary=f"edit {number:03d}")
    first = await logged_in.get(f"{BOOK}/{book.id}/history")
    entries = entries_of(first)
    assert len(entries) == 50 and entries[0]["entry-summary"] == "edit 055" and entries[-1]["entry-summary"] == "edit 006"
    assert f'href="{BOOK}/{book.id}/history?p=2"' in first.text and 'rel="prev"' not in first.text
    assert f'<a href="{BOOK}/{book.id}/history?p=2" rel="next">Older</a>' in first.text
    assert '<span class="disabled">Newer</span>' in first.text
    second = await logged_in.get(f"{BOOK}/{book.id}/history?p=2")
    assert [entry["entry-summary"] for entry in entries_of(second)] == [f"edit {n:03d}" for n in range(5, 0, -1)]
    assert f'href="{BOOK}/{book.id}/history"' in second.text and 'rel="next"' not in second.text
    assert f'<a href="{BOOK}/{book.id}/history" rel="prev">Newer</a>' in second.text
    assert '<span class="disabled">Older</span>' in second.text
    beyond = await logged_in.get(f"{BOOK}/{book.id}/history?p=9")
    assert beyond.status_code == 200 and entries_of(beyond) == []


BAD_PAGES = ["0", "000", "-1", "abc", "1.5", "%EF%BC%92", "9" * 10, "20002", "1&p=2", " 1", "1e2"]


@pytest.mark.parametrize("p", BAD_PAGES)
async def test_bad_page_numbers_are_400(logged_in, book, p):
    assert (await logged_in.get(f"{BOOK}/{book.id}/history?p={p}")).status_code == 400
    assert (await logged_in.get(f"{RECENT}?p={p}")).status_code == 400


async def test_an_empty_page_number_is_the_first_page(logged_in, book, adapter):
    await _insert(adapter, [_stored("models.Book", book.id)], summary="only")
    for path in (f"{BOOK}/{book.id}/history?p=", f"{RECENT}?p="):
        page = await logged_in.get(path)
        assert page.status_code == 200 and [entry["entry-summary"] for entry in entries_of(page)] == ["only"]


def _error_message(page) -> str:
    return unescape(re.search(r'<section class="card error-page">.*?<p>(.*?)</p>', page.text, re.DOTALL)[1])


@pytest.mark.parametrize("query", ["p=0", "p=000", "p=abc", "p=1&p=2", "x=1", "p=1&x=1&x=2"])
async def test_page_errors_read_exactly_like_the_list_page(logged_in, book, query):
    listing = await logged_in.get(f"{BOOK}/?{query}")
    history = await logged_in.get(f"{BOOK}/{book.id}/history?{query}")
    recent = await logged_in.get(f"{RECENT}?{query}")
    assert listing.status_code == history.status_code == recent.status_code == 400
    assert _error_message(listing) == _error_message(history) == _error_message(recent)


async def test_the_last_allowed_page_is_accepted(logged_in, book):
    assert (await logged_in.get(f"{BOOK}/{book.id}/history?p=20001")).status_code == 200
    assert (await logged_in.get(f"{RECENT}?p=20001")).status_code == 200


async def test_history_pages_reach_further_than_list_pages(logged_in, book):
    assert (await logged_in.get(f"{BOOK}/?p=202")).status_code == 400
    assert (await logged_in.get(f"{BOOK}/{book.id}/history?p=202")).status_code == 200
    assert (await logged_in.get(f"{RECENT}?p=202")).status_code == 200
    beyond = await logged_in.get(f"{RECENT}?p=20002")
    assert beyond.status_code == 400
    assert _error_message(beyond) == "parameter 'p': '20002' starts beyond row 1000000"


async def test_the_last_history_page_that_can_be_opened_has_no_older_link(logged_in, book, adapter, monkeypatch):
    monkeypatch.setattr("devadmin.web.views_history.MAX_OFFSET", 0)
    for number in range(51):
        await _insert(adapter, [_stored("models.Book", book.id)], summary=f"edit {number}")
    for path in (f"{BOOK}/{book.id}/history", RECENT):
        page = await logged_in.get(path)
        assert page.status_code == 200 and len(entries_of(page)) == 50
        assert 'rel="next"' not in page.text
        assert (await logged_in.get(f"{path}?p=2")).status_code == 400


async def test_unknown_query_parameters_are_400(logged_in, book):
    assert (await logged_in.get(f"{BOOK}/{book.id}/history?q=x")).status_code == 400
    assert (await logged_in.get(f"{RECENT}?o=1")).status_code == 400
    assert (await logged_in.get(f"{RECENT}?p=1&x=")).status_code == 400


async def test_only_get_is_allowed(logged_in, book):
    response = await post_form(logged_in, f"{BOOK}/{book.id}/history", {})
    assert response.status_code == 405 and response.headers["allow"] == "GET"
    assert (await post_form(logged_in, RECENT, {})).status_code == 405


async def test_a_row_keyed_history_is_reachable(make_kinds_logged_in):
    client = make_kinds_logged_in()
    created = await post_form(client, f"{CHARKEY}/add", {"code": "history"})
    assert created.status_code == 303
    change = await client.get(f"{CHARKEY}/history/")
    assert change.status_code == 200 and f'href="{CHARKEY}/history/history"' in change.text
    page = await client.get(f"{CHARKEY}/history/history")
    assert page.status_code == 200 and [entry["entry-kind"] for entry in entries_of(page)] == ["create"]
    assert (await client.get(f"{CHARKEY}/history")).status_code == 404


async def test_list_to_change_to_history_for_a_key_with_a_space_and_a_slash(make_kinds_logged_in):
    client = make_kinds_logged_in()
    await post_form(client, f"{CHARKEY}/add", {"code": "a/b c"})
    encoded = quote("a/b c", safe="")
    listing = await client.get(f"{CHARKEY}/")
    change_link = re.search(rf'href="({re.escape(CHARKEY)}/[^"]*)"', listing.text.split("<tbody>")[1])[1]
    assert change_link == f"{CHARKEY}/{encoded}/"
    change = await client.get(change_link)
    history_link = re.search(r'<div class="object-links">\s*<a href="([^"]*)">History</a>', change.text)[1]
    assert history_link == f"{CHARKEY}/{encoded}/history"
    page = await client.get(history_link)
    assert page.status_code == 200 and [entry["entry-kind"] for entry in entries_of(page)] == ["create"]
    recent = await client.get(RECENT)
    assert f'href="{CHARKEY}/{encoded}/history"' in recent.text


async def test_long_values_show_200_characters_and_the_rest_on_demand(logged_in, author):
    long_bio = "ж" * 5000
    await post_form(logged_in, f"{AUTHOR}/{author.id}/", {**form_of(author), "bio": long_bio})
    page = await logged_in.get(f"{AUTHOR}/{author.id}/history")
    assert long_bio in page.text
    details = re.findall(r"<details[^>]*>.*?</details>", page.text, re.DOTALL)
    assert any(long_bio in block for block in details) and "show all" in page.text
    outside = re.sub(r"<details[^>]*>.*?</details>", "", page.text, flags=re.DOTALL)
    assert outside.count("ж") == 200
    assert "Russian novelist" in outside


async def test_joiners_in_persian_text_and_emoji_reach_the_page_unchanged(logged_in, author):
    persian = "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    family = "\U0001f468\u200d\U0001f469\u200d\U0001f467"
    bio = f"{persian} {family}"
    await post_form(logged_in, f"{AUTHOR}/{author.id}/", {**form_of(author), "bio": bio})
    page = await logged_in.get(f"{AUTHOR}/{author.id}/history")
    [entry] = entries_of(page)
    assert _rows(entry)["Bio"] == ["Russian novelist", bio]
    assert bio in page.text and "\ufffd" not in page.text


async def test_history_pages_have_no_inline_code_and_carry_the_security_headers(logged_in, book):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    for path in (f"{BOOK}/{book.id}/history", RECENT, f"{BOOK}/999/history"):
        page = await logged_in.get(path)
        assert page.status_code == 200
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", page.text)
        assert not re.search(r"\sstyle=", page.text)
        assert not re.search(r"\son[a-z]+=", page.text)
        for name, value in SECURITY_HEADERS.items():
            assert page.headers[name] == value


async def test_history_pages_need_a_session(client, book):
    for path in (f"{BOOK}/{book.id}/history", RECENT):
        response = await client.get(path)
        assert response.status_code == 303 and "/dev-admin/login" in response.headers["location"]


async def test_object_history_costs_a_fixed_number_of_queries(logged_in, book, adapter, count_queries):
    await _insert(adapter, [_stored("models.Book", book.id)])
    with count_queries() as one:
        assert (await logged_in.get(f"{BOOK}/{book.id}/history")).status_code == 200
    for _ in range(60):
        await _insert(adapter, [_stored("models.Book", book.id), _stored("models.Author", 1)])
    with count_queries() as many:
        assert (await logged_in.get(f"{BOOK}/{book.id}/history")).status_code == 200
    with count_queries() as recent_one:
        assert (await logged_in.get(RECENT)).status_code == 200
    assert one.count == many.count <= 4
    assert recent_one.count <= 3


async def test_history_pages_never_write(logged_in, book, sql_statements):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    await post_form(logged_in, f"{BOOK}/{book.id}/delete", {})
    sql_statements.clear()
    assert (await logged_in.get(f"{BOOK}/{book.id}/history")).status_code == 200
    assert (await logged_in.get(RECENT)).status_code == 200
    assert sql_statements and not [sql for sql in sql_statements if _WRITES.match(sql)]


# Recent actions


async def test_recent_actions_lists_every_kind_newest_first(make_client, make_logged_in, book, author, adapter):
    first = make_client()
    assert (await login(first, "root@b.uz", "pw")).status_code == 303
    second = make_client()
    assert (await login(second, "root@b.uz", "wrong")).status_code == 401
    logged_in = make_logged_in()
    await post_form(logged_in, f"{AUTHOR}/add", {"name": "Added"})
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    publisher = make_logged_in(overrides={"models.Book": BookAdminWithPublish})
    await post_form(publisher, f"{BOOK}/action", {"action": "publish", "selected": [str(book.id)]})
    history = logged_in.devadmin.history
    async with history.action(actor=None, summary="Bulk fix", kind="custom", source="code") as act:
        current = await Book.get(id=book.id)
        before = history.snapshot(current)
        current.isbn = "fixed"
        await current.save()
        await act.record_update(current, before=before)
    await post_form(logged_in, f"{AUTHOR}/{author.id}/delete", {})
    page = await logged_in.get(RECENT)
    entries = entries_of(page)
    assert [entry["entry-kind"] for entry in entries] == [
        "delete", "custom", "action", "update", "create", "login_failed", "login"
    ]
    assert [entry["entry-source"] for entry in entries] == ["panel", "code", "panel", "panel", "panel", "panel", "panel"]
    assert entries[1]["entry-actor"] == "system" and entries[1]["entry-summary"] == "Bulk fix"
    assert entries[2]["entry-summary"] == "Publish selected books"
    assert entries[5]["entry-actor"] == "root@b.uz" and entries[5]["lines"] == []
    delete_lines = {line["text"]: line["link"] for line in entries[0]["lines"]}
    assert delete_lines == {
        "delete Author Leo Tolstoy": f"{AUTHOR}/{author.id}/history",
        "delete Book New": f"{BOOK}/{book.id}/history",
    }
    added = await Author.get(name="Added")
    assert entries[4]["lines"] == [{"text": "create Author Added", "link": f"{AUTHOR}/{added.id}/history"}]


class NoViewPublisherAdmin(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


async def test_changes_the_user_may_not_view_show_only_keys(make_logged_in, book, adapter):
    client = make_logged_in(
        overrides={"models.Book": BookAdmin, "models.Publisher": NoViewPublisherAdmin}, exclude_models=["models.Tag"]
    )
    await _insert(
        adapter,
        [
            _stored("models.Publisher", 3, "Secret House"),
            _stored("models.Tag", 4, "Secret Tag"),
            _stored("legacy.Gone", "k/1", "Secret Legacy"),
            _stored("models.Book", book.id, "Visible Book"),
        ],
        summary="mixed",
    )
    page = await client.get(RECENT)
    assert page.status_code == 200
    assert "Secret" not in page.text and "/m/models.Publisher/" not in page.text and "/m/legacy.Gone/" not in page.text
    [entry] = entries_of(page)
    assert entry["lines"] == [
        {"text": "update models.Publisher #3", "link": None},
        {"text": "update models.Tag #4", "link": None},
        {"text": "update legacy.Gone #k/1", "link": None},
        {"text": "update Book Visible Book", "link": f"{BOOK}/{book.id}/history"},
    ]


async def test_an_action_with_many_changes_shows_20_lines(logged_in, adapter):
    await _insert(adapter, [_stored("models.Book", number, f"Book {number}") for number in range(1, 31)], summary="bulk")
    [entry] = entries_of(await logged_in.get(RECENT))
    assert len(entry["lines"]) == 20 and entry["lines"][0]["text"] == "update Book Book 1"
    assert entry["change-more"] == "and 10 more"


async def test_recent_actions_pages_by_50(logged_in, adapter):
    for number in range(1, 56):
        await _insert(adapter, [], summary=f"action {number:03d}", kind="login", source="panel", actor_repr=f"user {number}")
    first = await logged_in.get(RECENT)
    entries = entries_of(first)
    assert len(entries) == 50 and entries[0]["entry-summary"] == "action 055"
    assert f'href="{RECENT}?p=2"' in first.text
    second = await logged_in.get(f"{RECENT}?p=2")
    assert [entry["entry-summary"] for entry in entries_of(second)] == [f"action {n:03d}" for n in range(5, 0, -1)]
    assert f'href="{RECENT}"' in second.text
    assert (await logged_in.get(f"{RECENT}?p=3")).status_code == 200


async def test_no_actions_recorded(logged_in):
    page = await logged_in.get(RECENT)
    assert page.status_code == 200 and "No actions recorded." in page.text


# Hostile stored text


async def test_failed_login_text_is_escaped_on_recent_actions(make_client, logged_in):
    evil = "<script>alert(1)</script>"
    anonymous = make_client()
    assert (await login(anonymous, evil, "pw")).status_code == 401
    page = await logged_in.get(RECENT)
    assert evil not in page.text and "&lt;script&gt;alert(1)&lt;/script&gt;" in page.text
    [entry] = entries_of(page)
    assert entry["entry-kind"] == "login_failed" and entry["entry-actor"] == evil


async def test_markup_in_values_reprs_and_summaries_is_escaped(logged_in, book, adapter):
    change = ChangeRecord(
        model_key="models.Book",
        object_pk=str(book.id),
        object_repr="<i>repr</i>",
        op="update",
        changes={"title": {"old": "<b>old</b>", "new": "<img src=x>"}, "author": {"old": None, "new": {"pk": 1, "repr": "<u>fk</u>"}}},
        snapshot={},
        field_labels={"title": {"label": "<em>Title</em>", "type": "str"}, "author": {"label": "Author", "type": "fk"}},
    )
    await _insert(adapter, [change], summary="<marquee>summary</marquee>", actor_repr="<blink>actor</blink>")
    for path in (f"{BOOK}/{book.id}/history", RECENT):
        text = (await logged_in.get(path)).text
        for markup in ("<i>", "<b>old", "<img", "<u>", "<em>", "<marquee>", "<blink>"):
            assert markup not in text
    history = (await logged_in.get(f"{BOOK}/{book.id}/history")).text
    assert "&lt;b&gt;old&lt;/b&gt;" in history and "&lt;img src=x&gt;" in history and "&lt;u&gt;fk&lt;/u&gt; (#1)" in history
    assert "&lt;marquee&gt;summary&lt;/marquee&gt;" in history and "&lt;blink&gt;actor&lt;/blink&gt;" in history
    assert "&lt;i&gt;repr&lt;/i&gt;" in (await logged_in.get(RECENT)).text


async def test_control_characters_in_stored_text_are_replaced(logged_in, book, adapter):
    change = _stored("models.Book", book.id, "a\x1b[31mred\nline")
    await _insert(adapter, [change], summary="sum\rmary\x07", actor_repr="act\u202eor")
    for path in (f"{BOOK}/{book.id}/history", RECENT):
        text = (await logged_in.get(path)).text
        assert "\x1b" not in text and "\x07" not in text and "\u202e" not in text and "\r" not in text
    [entry] = entries_of(await logged_in.get(RECENT))
    assert entry["entry-actor"] == "act\ufffdor" and entry["entry-summary"] == "sum\ufffdmary\ufffd"
    assert entry["lines"][0]["text"] == "update Book a\ufffd[31mred\ufffdline"


async def test_garbage_history_rows_do_not_break_the_pages(logged_in, book, adapter):
    garbage = ChangeRecord(
        model_key="models.Book",
        object_pk=str(book.id),
        object_repr="",
        op="update",
        changes={"title": [1, {"pk": None}], "price": {"old": {"deep": [[[1]]]}}, "ghost": "x"},
        snapshot=["not", "a", "dict"],
        field_labels={"title": "nope", "price": {"label": None, "type": 3}},
    )
    await _insert(adapter, [garbage])
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert page.status_code == 200 and len(entries_of(page)) == 1
    recent = await logged_in.get(RECENT)
    assert recent.status_code == 200
    assert entries_of(recent)[0]["lines"] == [{"text": f"update Book #{book.id}", "link": f"{BOOK}/{book.id}/history"}]


async def test_a_change_inside_a_larger_action_says_so(logged_in, book, adapter):
    await _insert(adapter, [_stored("models.Author", 1, "Writer", op="delete", changes={}), _stored("models.Book", book.id)], kind="delete")
    [entry] = entries_of(await logged_in.get(f"{BOOK}/{book.id}/history"))
    assert entry["entry-kind"] == "delete" and entry["notes"] == ["This object was changed by this action."]


def test_render_change_is_annotated_with_the_contract_type():
    assert inspect.signature(render_change).parameters["change"].annotation is ChangeRecord


@pytest.mark.parametrize("character", ["\u200b", "\u200e", "\u200f", "\u061c", "\ufeff"])
def test_invisible_direction_and_zero_width_characters_are_replaced(character):
    assert printable_line(f"a{character}b") == "a\ufffdb"
    assert printable_text(f"a{character}b\tc\nd\re") == "a\ufffdb\tc\nd\re"
    change = _change(
        changes={"title": {"old": f"x{character}y", "new": "p\tq\nr\rs"}},
        field_labels={"title": {"label": f"Ti{character}tle", "type": "str"}},
    )
    [row] = render_change(change, BOOK_FIELDS)
    assert (row.label, row.old, row.new) == ("Ti\ufffdtle", "x\ufffdy", "p\tq\nr\rs")


def test_render_module_is_listed_as_a_core_module():
    from tests.test_contract import CORE_MODULES

    assert "devadmin.history.render" in CORE_MODULES


# Display time zone


async def _timed_entry(adapter, book, moment):
    change = _change(
        changes={"published_on": {"old": None, "new": "2026-12-01"}, "seen_at": {"old": None, "new": "2026-12-01T10:30:00+00:00"}},
        field_labels={
            "published_on": {"label": "Published on", "type": "date"},
            "seen_at": {"label": "Seen at", "type": "datetime"},
        },
        pk=str(book.id),
    )
    action_id = await _insert(adapter, [change], summary="timed")
    await DevadminAction.filter(id=action_id).update(created_at=moment)


async def test_history_shows_times_in_the_display_zone(make_logged_in, book, adapter):
    await _timed_entry(adapter, book, datetime(2026, 12, 1, 22, 30, tzinfo=UTC))
    client = make_logged_in(timezone="Asia/Tashkent")
    page = await client.get(f"{BOOK}/{book.id}/history")
    (entry,) = entries_of(page)
    assert entry["entry-date"] == "2026-12-02 03:30" and entry["datetime"] == "2026-12-02T03:30:00+05:00"
    assert _rows(entry)["Published on"] == ["-", "2026-12-01"]
    assert _rows(entry)["Seen at (removed)"] == ["-", "2026-12-01T15:30:00+05:00"]
    assert '<p class="zone-note">Date-times are in Asia/Tashkent.</p>' in page.text


async def test_recent_actions_show_times_in_the_display_zone(make_logged_in, book, adapter):
    await _timed_entry(adapter, book, datetime(2026, 12, 1, 22, 30, tzinfo=UTC))
    client = make_logged_in(timezone="Asia/Tashkent")
    page = await client.get(RECENT)
    (entry,) = entries_of(page)
    assert entry["entry-date"] == "2026-12-02 03:30" and entry["datetime"] == "2026-12-02T03:30:00+05:00"
    assert '<p class="zone-note">Date-times are in Asia/Tashkent.</p>' in page.text
    home = await client.get("/dev-admin/")
    assert '<time datetime="2026-12-02T03:30:00+05:00">2026-12-02 03:30</time>' in home.text
    assert '<p class="zone-note">Date-times are in Asia/Tashkent.</p>' in home.text


async def test_pages_without_times_name_no_zone(make_logged_in, book):
    client = make_logged_in(timezone="Asia/Tashkent")
    assert "zone-note" not in (await client.get(f"{BOOK}/{book.id}/history")).text
    assert "zone-note" not in (await client.get(RECENT)).text
    assert "zone-note" not in (await client.get("/dev-admin/")).text


async def test_the_default_zone_is_named_utc(logged_in, book):
    await post_form(logged_in, f"{BOOK}/{book.id}/", {**form_of(book), "title": "New"})
    page = await logged_in.get(f"{BOOK}/{book.id}/history")
    assert entries_of(page)[0]["datetime"].endswith("+00:00")
    assert '<p class="zone-note">Date-times are in UTC.</p>' in page.text


# Many-to-many links


from devadmin.adapters.base import Filter  # noqa: E402
from tests.app.models import Tag  # noqa: E402


class _ScopedTags(ModelAdmin):
    def get_queryset_filters(self, request):
        return [Filter("name", "istartswith", "v")]


class _HiddenTags(ModelAdmin):
    def has_view_permission(self, request, obj=None):
        return False


async def _edit_tags(client, book, keys):
    return await post_form(client, f"{BOOK}/{book.id}/", {**form_of(book), "tags": ["", *map(str, keys)]})


async def test_the_history_page_shows_links_removed_and_added(logged_in, book):
    classic, russian, drama = [await Tag.create(name=name) for name in ("classic", "russian", "drama")]
    await book.tags.add(classic, russian)
    assert (await _edit_tags(logged_in, book, [russian.id, drama.id])).status_code == 303
    text = unescape((await logged_in.get(f"{BOOK}/{book.id}/history")).text)
    assert f"Removed: classic (#{classic.id})" in text and f"Added: drama (#{drama.id})" in text
    assert "russian" not in text


async def test_link_names_are_redacted_for_rows_and_models_the_viewer_cannot_see(make_logged_in, book):
    visible, secret = await Tag.create(name="visible"), await Tag.create(name="secret")
    writer = make_logged_in(overrides={"models.Book": BookAdmin})
    assert (await _edit_tags(writer, book, [visible.id, secret.id])).status_code == 303
    scoped = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": _ScopedTags})
    text = unescape((await scoped.get(f"{BOOK}/{book.id}/history")).text)
    assert f"visible (#{visible.id})" in text and f"#{secret.id}" in text and "secret" not in text
    hidden = make_logged_in(overrides={"models.Book": BookAdmin, "models.Tag": _HiddenTags})
    text = unescape((await hidden.get(f"{BOOK}/{book.id}/history")).text)
    assert "visible" not in text and "secret" not in text
    assert f"Added: #{visible.id}, #{secret.id}" in text
    full = unescape((await writer.get(f"{BOOK}/{book.id}/history")).text)
    assert f"Added: visible (#{visible.id}), secret (#{secret.id})" in full


async def test_entries_written_without_link_data_render_as_before(logged_in, book, adapter):
    action = ActionRecord(actor_id=None, actor_repr="system", kind="update", summary="", source="panel", ip=None, meta={})
    change = ChangeRecord(
        model_key="models.Book",
        object_pk=str(book.id),
        object_repr="Old",
        op="update",
        changes={"title": {"old": "Older", "new": "Old"}},
        snapshot={"title": "Old"},
        field_labels={"title": {"label": "Title", "type": "str"}},
    )
    await adapter.history.insert(action, [change])
    text = (await logged_in.get(f"{BOOK}/{book.id}/history")).text
    assert "Older" in text and "Tags" not in text.split("<main", 1)[1].split("</main>", 1)[0]


_BAD_JSON = {"malformed": "{not json", "empty": "", "huge": "[" + "9" * 5000 + "]"}


@pytest.mark.parametrize("column", ["meta", "changes", "snapshot", "field_labels"])
@pytest.mark.parametrize("bad", ["malformed", "empty", "huge"])
async def test_an_unreadable_history_row_is_listed_as_unreadable_and_breaks_nothing(logged_in, book, adapter, column, bad):
    from datetime import timedelta

    from tortoise import connections

    dialect = connections.get("default").capabilities.dialect
    if dialect != "sqlite" and bad != "huge":
        pytest.skip("PostgreSQL json columns refuse malformed text")
    table, key = ("devadmin_action", "id") if column == "meta" else ("devadmin_change", "action_id")
    placeholder = "?" if dialect == "sqlite" else "$1"
    cast = "" if dialect == "sqlite" else "::jsonb"

    async def spoil(action_id):
        await connections.get("default").execute_query(
            f'UPDATE "{table}" SET "{column}" = {placeholder}{cast} WHERE "{key}" = {action_id}', [_BAD_JSON[bad]]
        )

    data = {**form_of(book), "title": "Renamed"}
    assert (await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/", data)).status_code == 303
    (updated,) = await adapter.history.recent(0, 1)
    await spoil(updated.action_id)
    history = await logged_in.get(f"/dev-admin/m/models.Book/{book.id}/history")
    assert history.status_code == 200 and "This entry could not be read." in history.text
    assert "/revert" not in history.text
    revert = f"/dev-admin/m/models.Book/{book.id}/history/{updated.action_id}/revert"
    assert (await logged_in.get(revert)).status_code == 404
    assert (await post_form(logged_in, revert, {})).status_code == 404
    assert (await post_form(logged_in, f"/dev-admin/m/models.Book/{book.id}/delete", {})).status_code == 303
    (deleted,) = await adapter.history.recent(0, 1)
    await spoil(deleted.action_id)
    recent = await logged_in.get("/dev-admin/history")
    assert recent.status_code == 200 and recent.text.count("This entry could not be read.") == 2
    assert "/restore" not in recent.text
    assert (await logged_in.get("/dev-admin/")).status_code == 200
    history = await logged_in.get(f"/dev-admin/m/models.Book/{book.id}/history")
    assert history.status_code == 200 and history.text.count("This entry could not be read.") == 2
    assert "/revert" not in history.text and "/restore" not in history.text
    restore = f"/dev-admin/m/models.Book/{book.id}/history/{deleted.action_id}/restore"
    assert (await logged_in.get(restore)).status_code == 404
    assert (await post_form(logged_in, restore, {})).status_code == 404
    entries = await adapter.history.recent(0, 10)
    assert all(entry.unreadable for entry in entries[:2])
    assert await adapter.history.purge(datetime.now(UTC) + timedelta(days=1)) >= 2
    assert await adapter.history.recent(0, 10) == []


async def test_recent_actions_offers_no_restore_on_an_unreadable_entry_beside_a_readable_one(logged_in, adapter):
    from tortoise import connections

    async def deleted():
        action = ActionRecord(
            actor_id=None, actor_repr="system", kind="delete", summary="", source="panel", ip=None, meta={}
        )
        change = ChangeRecord(
            model_key="models.Tag",
            object_pk="9999",
            object_repr="Gone",
            op="delete",
            changes={},
            snapshot={"id": 9999, "name": "Gone"},
            field_labels={"id": {"label": "Id", "type": "int"}, "name": {"label": "Name", "type": "str"}},
        )
        await adapter.history.insert(action, [change])
        (entry,) = await adapter.history.recent(0, 1)
        return entry.action_id

    spoiled, readable = await deleted(), await deleted()
    dialect = connections.get("default").capabilities.dialect
    placeholder, cast = ("?", "") if dialect == "sqlite" else ("$1", "::jsonb")
    await connections.get("default").execute_query(
        f'UPDATE "devadmin_change" SET "snapshot" = {placeholder}{cast} WHERE "action_id" = {spoiled}',
        ["[" + "9" * 5000 + "]"],
    )
    recent = (await logged_in.get("/dev-admin/history")).text
    assert f"/history/{readable}/restore" in recent
    assert f"/history/{spoiled}/restore" not in recent
    assert recent.count("This entry could not be read.") == 1


async def _insert_meta(adapter, changes, meta, kind="update", source="panel"):
    action = ActionRecord(actor_id=None, actor_repr="system", kind=kind, summary="", source=source, ip=None, meta=meta)
    return await adapter.history.insert(action, changes)


async def test_recent_actions_and_home_read_few_rows_of_an_action_with_thousands_of_changes(logged_in, adapter, count_queries):
    await _insert(adapter, [_stored("models.Book", number, f"Book {number}") for number in range(1, 5001)], summary="huge")
    with count_queries() as counter:
        page = await logged_in.get(RECENT)
    [entry] = entries_of(page)
    assert len(entry["lines"]) == 20 and entry["change-more"] == "and 4980 more"
    assert counter.rows < 100
    with count_queries() as counter:
        home = await logged_in.get("/dev-admin/")
    assert "and 4997 more" in home.text and "Book 3<" in home.text and "Book 4<" not in home.text
    assert counter.rows < 100


async def test_recent_actions_count_the_inline_marker_beyond_the_shown_lines(logged_in, adapter, author):
    meta = {"inline": {"model": "models.Author", "pk": str(author.id)}}
    marker = ChangeRecord("models.Author", str(author.id), "Leo", "update", {}, {}, {})
    books = [_stored("models.Book", number, f"Book {number}") for number in range(1, 41)]
    await _insert_meta(adapter, [*books, marker], meta)
    [entry] = entries_of(await logged_in.get(RECENT))
    assert len(entry["lines"]) == 20 and entry["change-more"] == "and 20 more"
    home = await logged_in.get("/dev-admin/")
    assert "and 37 more" in home.text


async def test_recent_actions_offer_no_restore_for_an_object_deleted_twice_beyond_the_shown_lines(logged_in, adapter):
    def gone(pk, op="delete"):
        return ChangeRecord(
            model_key="models.Tag", object_pk=str(pk), object_repr=f"Gone {pk}", op=op, changes={},
            snapshot={"id": pk, "name": f"Gone {pk}"},
            field_labels={"id": {"label": "Id", "type": "int"}, "name": {"label": "Name", "type": "str"}},
        )

    changes = [gone(9001), gone(9002), gone(9003), *[_stored("models.Book", n) for n in range(1, 40)], gone(9002)]
    action_id = await _insert_meta(adapter, changes, {}, kind="delete")
    page = (await logged_in.get(RECENT)).text
    assert f"/m/models.Tag/9001/history/{action_id}/restore" in page
    assert f"/m/models.Tag/9003/history/{action_id}/restore" in page
    assert f"/m/models.Tag/9002/history/{action_id}/restore" not in page


async def test_the_history_of_a_parent_reads_its_inline_saves_in_a_fixed_number_of_queries(logged_in, adapter, author, count_queries):
    meta = {"inline": {"model": "models.Author", "pk": str(author.id)}}
    marker = ChangeRecord("models.Author", str(author.id), "Leo", "update", {}, {}, {})

    async def save(size):
        books = [_stored("models.Book", 1000 + number, f"Book {number}") for number in range(size)]
        await _insert_meta(adapter, [*books, marker], meta)

    await save(300)
    with count_queries() as one:
        await logged_in.get(f"{AUTHOR}/{author.id}/history")
    for size in (2, 25, 300, 300):
        await save(size)
    with count_queries() as five:
        page = await logged_in.get(f"{AUTHOR}/{author.id}/history")
    entries = entries_of(page)
    assert [len(entry["lines"]) for entry in entries] == [20, 20, 20, 2, 20]
    assert [entry.get("change-more") for entry in entries] == ["and 280 more", "and 280 more", "and 5 more", None, "and 280 more"]
    assert five.count == one.count and five.rows < 200


async def test_the_revert_page_reads_only_the_change_of_its_object(logged_in, adapter, book, count_queries):
    changes = [_stored("models.Book", 100000 + number) for number in range(1500)]
    action_id = await _insert(adapter, [*changes, _stored("models.Book", book.id, changes={"title": {"old": "Before", "new": book.title}})])
    with count_queries() as counter:
        page = await logged_in.get(f"{BOOK}/{book.id}/history/{action_id}/revert")
    assert page.status_code == 200 and "Before" in page.text
    assert counter.rows < 50


async def test_the_revert_page_still_refuses_an_object_changed_twice_by_the_action(logged_in, adapter, book):
    twice = [_stored("models.Book", book.id), *[_stored("models.Book", 100000 + n) for n in range(30)], _stored("models.Book", book.id)]
    action_id = await _insert(adapter, twice)
    assert (await logged_in.get(f"{BOOK}/{book.id}/history/{action_id}/revert")).status_code == 404


async def test_the_restore_page_refuses_an_action_larger_than_it_can_read(make_logged_in, adapter, count_queries):
    client = make_logged_in(max_cascade_rows=1)

    def gone(pk):
        return ChangeRecord(
            model_key="models.Tag", object_pk=str(pk), object_repr=f"Gone {pk}", op="delete", changes={},
            snapshot={"id": pk, "name": f"Gone {pk}"},
            field_labels={"id": {"label": "Id", "type": "int"}, "name": {"label": "Name", "type": "str"}},
        )

    small = await _insert_meta(client.devadmin.config.adapter, [gone(n) for n in range(1, 1002)], {}, kind="delete", source="code")
    large = await _insert_meta(client.devadmin.config.adapter, [gone(n) for n in range(1, 1003)], {}, kind="delete", source="code")
    assert (await client.get(f"/dev-admin/m/models.Tag/1/history/{small}/restore")).status_code == 200
    with count_queries() as counter:
        page = await client.get(f"/dev-admin/m/models.Tag/1/history/{large}/restore")
    assert page.status_code == 400
    assert "That action changed 1002 rows, more than the 1001 a restore can handle here" in unescape(page.text)
    assert counter.rows < 20
    posted = await post_form(client, f"/dev-admin/m/models.Tag/1/history/{large}/restore", {"_related": "1"})
    assert posted.status_code == 400 and "more than the 1001" in unescape(posted.text)
