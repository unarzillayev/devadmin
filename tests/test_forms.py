import dataclasses
import re
import uuid
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import Enum
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from tortoise import connections

from devadmin.adapters.base import FieldInfo, FieldType, Relation
from devadmin.core.forms import (
    FormField,
    FormResult,
    field_zones,
    form_fields,
    initial_values,
    parse_field,
    parse_form,
    resolve_fk_values,
)
from devadmin.core.site import Site
from devadmin.history.diff import build_change
from tests.app.kinds import BigKey, CharKey, Gadget, Level, Link, Node, Pairing, Preset, Profile, SmallKey, Sticker
from tests.app.models import Account, Author, Book, Publisher, Review, Status, Tag


@pytest.fixture
def book_fields(db, adapter):
    return {f.name: f for f in adapter.describe(Book)}


@pytest.fixture
def kinds_site(kinds_db, make_config):
    built = Site(make_config())
    built.build()
    return built


def info(
    name: str,
    kind: FieldType,
    *,
    nullable: bool = False,
    pk: bool = False,
    editable: bool = True,
    max_length: int | None = None,
    choices: list[tuple[Any, str]] | None = None,
    has_default: bool = False,
    relation: Relation | None = None,
    decimal_places: int | None = None,
) -> FieldInfo:
    return FieldInfo(
        name=name,
        label=name.capitalize(),
        type=kind,
        nullable=nullable,
        pk=pk,
        unique=False,
        editable=editable,
        max_length=max_length,
        choices=choices,
        has_default=has_default,
        relation=relation,
        column=f"{name}_col",
        decimal_places=decimal_places,
    )


def editable(field: FieldInfo, *, is_new: bool = False) -> FormField:
    return FormField(info=field, widget="text", readonly=False, is_new=is_new)


@pytest.mark.parametrize("name, raw, expected", [
    ("price", "9.90", Decimal("9.90")),
    ("published_on", "2026-12-01", date(2026, 12, 1)),
    ("status", "published", "published"),
    ("meta", '{"a": 1}', {"a": 1}),
    ("published_on", "", None),
    ("title", "", ""),
])
def test_parse_field(book_fields, name, raw, expected):
    assert parse_field(book_fields[name], raw) == expected


@pytest.mark.parametrize("name, raw, message", [
    ("price", "abc", "Enter a number."),
    ("price", "", "This field is required."),
    ("status", "nope", "Not a valid choice."),
    ("meta", "{bad", "Enter valid JSON."),
    ("isbn", "x" * 300, "At most 20 characters."),
])
def test_parse_field_errors(book_fields, name, raw, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_field(book_fields[name], raw)


def test_form_skips_readonly_and_sensitive(site):
    fields = form_fields(site.get("models.Account"), {"password_hash", "api_token"}, is_new=False, view_only=False)
    names = [f.info.name for f in fields]
    assert "password_hash" not in names and "api_token" not in names
    result = parse_form(fields, {"id": "999", "email": "n@b.uz", "is_superuser": "on"})
    assert "id" not in result.data and result.data["is_superuser"] is True and result.data["is_active"] is False


def test_view_only_makes_everything_readonly(site):
    fields = form_fields(site.get("models.Book"), set(), is_new=False, view_only=True)
    assert all(f.readonly for f in fields)


def test_errors_keep_the_submitted_text(site):
    fields = form_fields(site.get("models.Book"), set(), is_new=True, view_only=False)
    result = parse_form(fields, {"title": "T", "price": "abc", "isbn": "1", "status": "draft", "author": "1"})
    assert not result.ok and result.errors["price"] == "Enter a number." and result.raw["price"] == "abc"


def test_widgets_by_type(kinds_site):
    book = {f.info.name: f.widget for f in form_fields(kinds_site.get("models.Book"), set(), is_new=False, view_only=False)}
    assert book == {
        "id": "number",
        "title": "text",
        "isbn": "text",
        "price": "number",
        "status": "select",
        "published_on": "date",
        "meta": "json",
        "author": "autocomplete",
        "publisher": "autocomplete",
        "tags": "links",
    }
    gadget = {f.info.name: f.widget for f in form_fields(kinds_site.get("kinds.Gadget"), set(), is_new=False, view_only=False)}
    assert gadget["id"] == "text" and gadget["ratio"] == "number" and gadget["happened_at"] == "datetime-local"
    assert gadget["at_time"] == "time" and gadget["level"] == "select" and gadget["owner"] == "autocomplete"
    assert gadget["duration"] == "readonly" and gadget["blob"] == "readonly"
    author = {f.info.name: f.widget for f in form_fields(kinds_site.get("models.Author"), set(), is_new=False, view_only=False)}
    assert author["bio"] == "textarea"
    account = {f.info.name: f.widget for f in form_fields(kinds_site.get("models.Account"), set(), is_new=False, view_only=False)}
    assert account["is_superuser"] == "checkbox"


def test_nullable_bool_is_a_three_way_select():
    field = info("flag", FieldType.BOOL, nullable=True)
    assert parse_field(field, "") is None
    assert parse_field(field, None) is None
    assert parse_field(field, "1") is True
    assert parse_field(field, "0") is False
    with pytest.raises(ValueError, match=re.escape("Not a valid choice.")):
        parse_field(field, "on")


def test_nullable_bool_gets_the_select_widget(make_site):
    built = make_site()
    admin = built.get("models.Account")
    nullable = info("flag", FieldType.BOOL, nullable=True)
    admin.fields.append(nullable)
    admin.form_fields.append("flag")
    fields = {f.info.name: f for f in form_fields(admin, set(), is_new=False, view_only=False)}
    assert fields["flag"].widget == "select"
    assert fields["flag"].options == [("", "---------"), ("1", "Yes"), ("0", "No")]


def test_select_options():
    status = FormField(info("status", FieldType.ENUM, choices=[("draft", "draft"), ("published", "published")]), "select", False)
    level = FormField(info("level", FieldType.ENUM, nullable=True, choices=[(1, "low"), (2, "high")]), "select", False)
    assert status.options == [("draft", "draft"), ("published", "published")]
    assert level.options == [("", "---------"), ("1", "low"), ("2", "high")]
    assert FormField(info("title", FieldType.STR), "text", False).options == []


def test_checkbox_present_is_true_absent_is_false():
    field = info("flag", FieldType.BOOL)
    assert parse_field(field, "on") is True
    assert parse_field(field, None) is False
    assert parse_field(field, "") is False


def test_readonly_rules(site):
    admin = site.get("models.Book")
    admin.readonly_fields.add("title")
    existing_fields = form_fields(admin, set(), is_new=False, view_only=False)
    new_fields = form_fields(admin, set(), is_new=True, view_only=False)
    existing = {f.info.name: f.readonly for f in existing_fields}
    new = {f.info.name: f.readonly for f in new_fields}
    assert existing["id"] and new["id"]
    assert existing["title"] and new["title"]
    assert not existing["tags"] and not new["tags"]
    assert not existing["isbn"] and not new["isbn"]
    for fields in (existing_fields, new_fields):
        result = parse_form(fields, {"id": "9", "title": "Posted", "tags": "1", "isbn": "x"})
        assert "title" not in result.data and "id" not in result.data and "tags" not in result.data
        assert result.data["isbn"] == "x"


def test_auto_now_fields_are_never_read(kinds_site):
    admin = kinds_site.get("kinds.Gadget")
    for is_new in (True, False):
        fields = {f.info.name: f for f in form_fields(admin, set(), is_new=is_new, view_only=False)}
        assert fields["created_at"].readonly and fields["updated_at"].readonly
        result = parse_form(list(fields.values()), {
            "code": "c", "created_at": "2026-01-01T00:00", "updated_at": "2026-01-01T00:00",
        })
        assert "created_at" not in result.data and "updated_at" not in result.data


def test_editable_primary_key_only_for_a_new_object(kinds_site):
    admin = kinds_site.get("kinds.CharKey")
    existing = form_fields(admin, set(), is_new=False, view_only=False)
    new = form_fields(admin, set(), is_new=True, view_only=False)
    assert existing[0].readonly and existing[0].is_new is False
    assert not new[0].readonly and new[0].is_new is True
    assert parse_form(existing, {"code": "other"}).data == {}
    assert parse_form(new, {"code": "abc"}).data == {"code": "abc"}


def test_sensitive_argument_is_honoured_even_when_the_admin_lists_the_field(site):
    admin = site.get("models.Book")
    fields = form_fields(admin, {"isbn"}, is_new=False, view_only=False)
    assert "isbn" not in [f.info.name for f in fields]
    assert "isbn" not in parse_form(fields, {"isbn": "x"}).data


def test_only_editable_form_fields_are_read(site):
    fields = form_fields(site.get("models.Book"), set(), is_new=False, view_only=False)
    submitted = {
        "id": "5", "title": "T", "isbn": "1", "price": "1", "status": "draft", "author": "1",
        "tags": "1,2", "csrf_token": "x", "_save": "Save", "unknown": "y",
    }
    result = parse_form(fields, submitted)
    assert result.ok
    assert set(result.data) == {"title", "isbn", "price", "status", "published_on", "meta", "author", "publisher"}
    assert set(result.raw) == set(result.data)


def test_view_only_reads_nothing(site):
    fields = form_fields(site.get("models.Book"), set(), is_new=False, view_only=True)
    result = parse_form(fields, {"title": "T"})
    assert result.ok and result.data == {} and result.raw == {} and result.errors == {}


def test_blank_required_field_with_default_is_omitted_on_create_only():
    count = info("count", FieldType.INT, has_default=True)
    assert parse_form([editable(count, is_new=True)], {"count": ""}).data == {}
    assert parse_form([editable(count, is_new=True)], {}).data == {}
    result = parse_form([editable(count, is_new=False)], {"count": " "})
    assert result.errors == {"count": "This field is required."}
    no_default = info("rating", FieldType.INT)
    assert parse_form([editable(no_default, is_new=True)], {}).errors == {"rating": "This field is required."}


def test_raw_keeps_submitted_text_and_checkbox_state():
    fields = [
        editable(info("count", FieldType.INT)),
        editable(info("flag", FieldType.BOOL)),
        editable(info("off", FieldType.BOOL)),
        editable(info("note", FieldType.STR, nullable=True)),
    ]
    result = parse_form(fields, {"count": " 1x ", "flag": "on"})
    assert result.raw == {"count": " 1x ", "flag": "on", "off": "", "note": ""}
    assert result.errors == {"count": "Enter a whole number."}
    assert result.data == {"flag": True, "off": False, "note": None}
    assert not result.ok


def test_form_result_ok():
    assert FormResult(data={}, errors={}, raw={}).ok
    assert not FormResult(data={}, errors={"a": "b"}, raw={}).ok


@pytest.mark.parametrize("kind, raw, expected", [
    (FieldType.INT, " 42 ", 42),
    (FieldType.INT, "-7", -7),
    (FieldType.INT, "007", 7),
    (FieldType.INT, "0" * 5000 + "1", 1),
    (FieldType.INT, "-" + "0" * 5000, 0),
    (FieldType.INT, "0" * 5000, 0),
    (FieldType.INT, "-" + "0" * 5000 + "12", -12),
    (FieldType.DECIMAL, "9.90", Decimal("9.90")),
    (FieldType.DECIMAL, "-1.50", Decimal("-1.50")),
    (FieldType.DECIMAL, "+3", Decimal("3")),
    (FieldType.DECIMAL, ".5", Decimal("0.5")),
    (FieldType.FLOAT, "0.1", 0.1),
    (FieldType.FLOAT, "-2", -2.0),
    (FieldType.STR, "  padded  ", "padded"),
    (FieldType.TEXT, "  keep\r\nlines  ", "  keep\nlines  "),
    (FieldType.DATE, "2026-12-01", date(2026, 12, 1)),
    (FieldType.TIME, "13:45", time(13, 45, tzinfo=UTC)),
    (FieldType.TIME, "13:45:07", time(13, 45, 7, tzinfo=UTC)),
    (FieldType.TIME, "13:45:07.25", time(13, 45, 7, 250000, tzinfo=UTC)),
    (FieldType.DATETIME, "2026-12-01T10:30", datetime(2026, 12, 1, 10, 30, tzinfo=UTC)),
    (FieldType.DATETIME, "2026-12-01T10:30:05.123456", datetime(2026, 12, 1, 10, 30, 5, 123456, tzinfo=UTC)),
    (FieldType.DATETIME, "2026-12-01T10:30:05Z", datetime(2026, 12, 1, 10, 30, 5, tzinfo=UTC)),
    (FieldType.DATETIME, "2026-12-01T15:30:05+05:00", datetime(2026, 12, 1, 10, 30, 5, tzinfo=UTC)),
    (FieldType.JSON, ' [1, "ü"] ', [1, "ü"]),
    (FieldType.JSON, "0", 0),
    (FieldType.UUID, "12345678-1234-5678-1234-567812345678", uuid.UUID("12345678-1234-5678-1234-567812345678")),
    (FieldType.FK, " 12 ", "12"),
])
def test_parse_values(kind, raw, expected):
    value = parse_field(info("f", kind), raw)
    assert value == expected and type(value) is type(expected)
    if isinstance(expected, (datetime, time)):
        assert value.utcoffset() == timedelta(0)


@pytest.mark.parametrize("kind, raw, message", [
    (FieldType.INT, "1.0", "Enter a whole number."),
    (FieldType.INT, "1e3", "Enter a whole number."),
    (FieldType.INT, "٣", "Enter a whole number."),
    (FieldType.INT, "+1", "Enter a whole number."),
    (FieldType.INT, "1" * 5000, "Enter a smaller number."),
    (FieldType.DECIMAL, "NaN", "Enter a number."),
    (FieldType.DECIMAL, "Infinity", "Enter a number."),
    (FieldType.DECIMAL, "1e3", "Enter a number."),
    (FieldType.DECIMAL, "1.2.3", "Enter a number."),
    (FieldType.DECIMAL, "٣", "Enter a number."),
    (FieldType.DECIMAL, "1,5", "Enter a number."),
    (FieldType.FLOAT, "nan", "Enter a number."),
    (FieldType.FLOAT, "inf", "Enter a number."),
    (FieldType.FLOAT, "1e3", "Enter a number."),
    (FieldType.FLOAT, "9" * 400, "Enter a number."),
    (FieldType.DATE, "01.12.2026", "Enter a valid date."),
    (FieldType.DATE, "2026-02-30", "Enter a valid date."),
    (FieldType.DATE, "20261201", "Enter a valid date."),
    (FieldType.TIME, "25:00", "Enter a valid time."),
    (FieldType.TIME, "1:00", "Enter a valid time."),
    (FieldType.DATETIME, "2026-12-01", "Enter a valid date and time."),
    (FieldType.DATETIME, "2026-12-01 10:30", "Enter a valid date and time."),
    (FieldType.DATETIME, "2026-13-01T10:30", "Enter a valid date and time."),
    (FieldType.JSON, "NaN", "Enter valid JSON."),
    (FieldType.JSON, "[" * 100000, "JSON nested more than 100 levels deep cannot be saved."),
    (FieldType.JSON, "null", "This field is required."),
    (FieldType.JSON, "  ", "This field is required."),
    (FieldType.UUID, "not-a-uuid", "Enter a valid UUID."),
    (FieldType.DATE, "", "This field is required."),
    (FieldType.FK, "", "This field is required."),
    (FieldType.ENUM, "", "This field is required."),
    (FieldType.STR, "x" * 1_000_001, "Value is too long."),
    (FieldType.INT, "1" * 1_000_001, "Value is too long."),
])
def test_parse_errors(kind, raw, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_field(info("f", kind), raw)


def test_blank_values_of_nullable_fields_are_none():
    for kind in (FieldType.INT, FieldType.DECIMAL, FieldType.FLOAT, FieldType.STR, FieldType.TEXT, FieldType.DATE,
                 FieldType.TIME, FieldType.DATETIME, FieldType.JSON, FieldType.UUID, FieldType.FK, FieldType.ENUM):
        assert parse_field(info("f", kind, nullable=True, choices=[]), "") is None
        assert parse_field(info("f", kind, nullable=True, choices=[]), None) is None
    assert parse_field(info("f", FieldType.JSON, nullable=True), "null") is None
    assert parse_field(info("f", FieldType.TEXT), "") == ""
    assert parse_field(info("f", FieldType.TEXT), "   ") == "   "


def test_enum_returns_the_choice_value_in_its_own_type():
    level = info("level", FieldType.ENUM, choices=[(1, "low"), (2, "high")])
    assert parse_field(level, " 2 ") == 2 and type(parse_field(level, "2")) is int
    with pytest.raises(ValueError, match=re.escape("Not a valid choice.")):
        parse_field(level, "high")


def test_max_length_counts_characters():
    field = info("code", FieldType.STR, max_length=3)
    assert parse_field(field, "üüü") == "üüü"
    with pytest.raises(ValueError, match=re.escape("At most 3 characters.")):
        parse_field(field, "üüüü")


def test_fields_that_cannot_be_edited_are_never_parsed():
    for kind in (FieldType.M2M, FieldType.UNSUPPORTED):
        with pytest.raises(ValueError, match=re.escape("This field cannot be edited.")):
            parse_field(info("f", kind), "1")


def test_initial_values_for_a_new_object(site):
    fields = form_fields(site.get("models.Book"), set(), is_new=True, view_only=False)
    assert initial_values(fields, {}) == {f.info.name: "" for f in fields}


def test_initial_values_text_forms():
    fields = [
        editable(info("price", FieldType.DECIMAL)),
        editable(info("big", FieldType.DECIMAL)),
        editable(info("ratio", FieldType.FLOAT)),
        editable(info("huge", FieldType.FLOAT)),
        editable(info("at", FieldType.DATETIME)),
        editable(info("t", FieldType.TIME)),
        editable(info("ms", FieldType.DATETIME)),
        editable(info("flag", FieldType.BOOL)),
        editable(info("maybe", FieldType.BOOL, nullable=True)),
        editable(info("status", FieldType.ENUM, choices=[("draft", "draft")])),
        editable(info("meta", FieldType.JSON)),
        editable(info("owner", FieldType.FK)),
        editable(info("gone", FieldType.STR, nullable=True)),
    ]
    row = {
        "price_col": Decimal("9.90"),
        "big_col": Decimal("1E+2"),
        "ratio_col": 0.1,
        "huge_col": 1e20,
        "at_col": datetime(2026, 12, 1, 15, 30, tzinfo=timezone(timedelta(hours=5))),
        "t_col": time(1, 2, 3, 500, tzinfo=UTC),
        "ms_col": datetime(2026, 12, 1, 10, 30, 5, 123456, tzinfo=UTC),
        "flag_col": True,
        "maybe_col": False,
        "status_col": Status.draft,
        "meta_col": {"b": "ü", "a": [1]},
        "owner_col": 7,
        "gone_col": None,
    }
    assert initial_values(fields, row) == {
        "price": "9.90",
        "big": "100",
        "ratio": "0.1",
        "huge": "100000000000000000000",
        "at": "2026-12-01T10:30:00",
        "t": "01:02:03",
        "ms": "2026-12-01T10:30:05.123",
        "flag": "on",
        "maybe": "0",
        "status": "draft",
        "meta": '{\n  "b": "ü",\n  "a": [\n    1\n  ]\n}',
        "owner": "7",
        "gone": "",
    }


def test_initial_values_cover_readonly_fields(site):
    fields = form_fields(site.get("models.Book"), set(), is_new=False, view_only=True)
    values = initial_values(fields, {"id": 3, "title": "T", "author_id": 1})
    assert values["id"] == "3" and values["title"] == "T" and values["author"] == "1" and values["tags"] == ""


class Colour(str, Enum):
    red = "red"
    blue = "blue"


ROUND_TRIP = [
    (FieldType.DECIMAL, False, Decimal("9.90")),
    (FieldType.DECIMAL, False, Decimal("0.00")),
    (FieldType.DECIMAL, False, Decimal("-1.50")),
    (FieldType.DECIMAL, False, Decimal("1E+1")),
    (FieldType.DECIMAL, False, Decimal("9.9")),
    (FieldType.INT, False, -12),
    (FieldType.INT, False, 0),
    (FieldType.FLOAT, False, 0.1),
    (FieldType.FLOAT, False, -2.5),
    (FieldType.FLOAT, False, 1e20),
    (FieldType.FLOAT, False, 1e-7),
    (FieldType.FLOAT, False, 1.7976931348623157e308),
    (FieldType.STR, False, ""),
    (FieldType.STR, False, "Привет"),
    (FieldType.TEXT, False, "  two\nlines  "),
    (FieldType.TEXT, False, ""),
    (FieldType.BOOL, False, True),
    (FieldType.BOOL, False, False),
    (FieldType.BOOL, True, True),
    (FieldType.BOOL, True, False),
    (FieldType.DATE, False, date(2026, 12, 1)),
    (FieldType.DATE, False, date(1, 1, 1)),
    (FieldType.TIME, False, time(13, 45, 7, tzinfo=UTC)),
    (FieldType.TIME, False, time(13, 45, 7, 123000, tzinfo=UTC)),
    (FieldType.TIME, False, time(0, 0, tzinfo=UTC)),
    (FieldType.DATETIME, False, datetime(2026, 12, 1, 10, 30, 5, 123000, tzinfo=UTC)),
    (FieldType.DATETIME, False, datetime(2026, 12, 1, 15, 30, tzinfo=timezone(timedelta(hours=5)))),
    (FieldType.DATETIME, False, datetime(2026, 12, 1, 0, 0, tzinfo=timezone(timedelta(hours=-3, minutes=-30)))),
    (FieldType.ENUM, False, "draft"),
    (FieldType.ENUM, False, "published"),
    (FieldType.ENUM, False, Colour.blue),
    (FieldType.ENUM, False, Level.low),
    (FieldType.ENUM, False, 2),
    (FieldType.JSON, False, {"z": {"ü": ["ä", 1.5, None, True]}, "a": []}),
    (FieldType.JSON, False, [3, 1, 2]),
    (FieldType.JSON, False, "text"),
    (FieldType.JSON, False, 0),
    (FieldType.UUID, False, uuid.UUID("12345678-1234-5678-1234-567812345678")),
    *[
        (kind, True, None)
        for kind in (FieldType.INT, FieldType.DECIMAL, FieldType.FLOAT, FieldType.STR, FieldType.TEXT, FieldType.BOOL,
                     FieldType.DATE, FieldType.TIME, FieldType.DATETIME, FieldType.ENUM, FieldType.JSON, FieldType.UUID)
    ],
]


def _choices_for(value: Any) -> list[tuple[Any, str]] | None:
    if isinstance(value, Colour) or value in ("draft", "published"):
        return [(member.value, member.name) for member in Colour] + [("draft", "draft"), ("published", "published")]
    return [(member.value, member.name) for member in Level]


@pytest.mark.parametrize("kind, nullable, value", ROUND_TRIP)
def test_untouched_form_reproduces_the_row(kind, nullable, value):
    field = info("f", kind, nullable=nullable, choices=_choices_for(value) if kind is FieldType.ENUM else None)
    form = [editable(field)]
    result = parse_form(form, initial_values(form, {"f_col": value}))
    assert result.ok, result.errors
    parsed = result.data["f"]
    assert parsed == value
    if isinstance(value, Enum):
        assert type(parsed) is type(value.value)
    else:
        assert type(parsed) is type(value)
    if isinstance(value, datetime):
        assert parsed.utcoffset() == timedelta(0) and parsed.timestamp() == value.timestamp()


def test_fk_round_trip_text():
    field = info("owner", FieldType.FK, relation=Relation("fk", "models.Author", "id"))
    form = [editable(field)]
    result = parse_form(form, initial_values(form, {"owner_col": 7}))
    resolve_fk_values(form, result, lambda f, text: int(text))
    assert result.ok and result.data == {"owner": 7}


@pytest.mark.parametrize("kind, value, parsed", [
    (FieldType.STR, "  padded ", "padded"),
    (FieldType.TEXT, "a\r\nb", "a\nb"),
])
def test_values_a_form_cannot_reproduce(kind, value, parsed):
    form = [editable(info("f", kind, nullable=True))]
    assert parse_form(form, initial_values(form, {"f_col": value})).data == {"f": parsed}
    assert parse_form(form, initial_values(form, {"f_col": ""})).data == {"f": None}


def test_resolve_fk_values_converts_and_reports_bad_keys():
    author = info("author", FieldType.FK, relation=Relation("fk", "models.Author", "id"))
    publisher = info("publisher", FieldType.FK, nullable=True, relation=Relation("fk", "models.Publisher", "id"))
    owner = info("owner", FieldType.FK, nullable=True, relation=Relation("fk", "models.Author", "id"))
    locked = info("locked", FieldType.FK, relation=Relation("fk", "models.Author", "id"))
    fields = [editable(author), editable(publisher), editable(owner), FormField(locked, "autocomplete", True)]
    result = parse_form(fields, {"author": "12", "publisher": "", "owner": "x", "locked": "5"})
    seen = []

    def convert(field: FieldInfo, text: str) -> Any:
        seen.append((field.name, text))
        return int(text)

    resolve_fk_values(fields, result, convert)
    assert seen == [("author", "12"), ("owner", "x")]
    assert result.data == {"author": 12, "publisher": None}
    assert result.errors == {"owner": "Not a valid choice."}
    assert result.raw["owner"] == "x"


UNCHANGED_CASES = [
    pytest.param(info("f", FieldType.STR, nullable=True), "", id="nullable-str-empty"),
    pytest.param(info("f", FieldType.STR), "  padded ", id="str-surrounding-spaces"),
    pytest.param(info("f", FieldType.TEXT, nullable=True), "", id="nullable-text-empty"),
    pytest.param(info("f", FieldType.TEXT), "a\r\nb", id="text-crlf"),
    pytest.param(info("f", FieldType.FLOAT), float("nan"), id="float-nan"),
    pytest.param(info("f", FieldType.FLOAT), float("inf"), id="float-inf"),
    pytest.param(info("f", FieldType.DECIMAL), Decimal("NaN"), id="decimal-nan"),
    pytest.param(info("f", FieldType.DECIMAL), Decimal("Infinity"), id="decimal-infinity"),
    pytest.param(info("f", FieldType.DATETIME), datetime(2026, 12, 1, 10, 30, 5, 123456, tzinfo=UTC), id="datetime-micro"),
    pytest.param(info("f", FieldType.TIME), time(1, 2, 3, 456789, tzinfo=UTC), id="time-micro"),
    pytest.param(info("f", FieldType.DATETIME), datetime(1, 1, 1, tzinfo=timezone(timedelta(hours=5))), id="datetime-min"),
]


@pytest.mark.parametrize("field, value", UNCHANGED_CASES)
def test_unchanged_input_is_never_written(field, value):
    form = [editable(field), editable(info("other", FieldType.STR))]
    initial = initial_values(form, {"f_col": value, "other_col": "x"})
    untouched = parse_form(form, initial, initial)
    assert untouched.ok and untouched.data == {} and untouched.raw == initial
    edited = parse_form(form, {**initial, "other": "y"}, initial)
    assert edited.ok and edited.data == {"other": "y"}


@pytest.mark.parametrize("field, initial_text, submitted", [
    (info("f", FieldType.DECIMAL, decimal_places=2), "9.90", "9.9"),
    (info("f", FieldType.DECIMAL), "10", "10.000"),
    (info("f", FieldType.DATETIME), "2026-12-01T10:30:00", "2026-12-01T10:30"),
    (info("f", FieldType.DATETIME), "2026-12-01T10:30:05.100", "2026-12-01T10:30:05.1"),
    (info("f", FieldType.TIME), "10:30:00", "10:30"),
    (info("f", FieldType.JSON), '{\n  "a": 1,\n  "b": [2]\n}', '{"b":[2],"a":1}'),
    (info("f", FieldType.FK), "7", " 7 "),
    (info("f", FieldType.INT), "7", "07"),
    (info("f", FieldType.BOOL), "on", "yes"),
    (info("f", FieldType.TEXT), "a\nb", "a\r\nb"),
])
def test_browser_normalised_text_counts_as_unchanged(field, initial_text, submitted):
    form = [editable(field)]
    result = parse_form(form, {"f": submitted}, {"f": initial_text})
    assert result.ok and result.data == {} and result.raw == {"f": submitted}


@pytest.mark.parametrize("field, initial_text, submitted, expected", [
    (info("f", FieldType.DECIMAL), "9.90", "9.91", Decimal("9.91")),
    (info("f", FieldType.BOOL), "on", None, False),
    (info("f", FieldType.BOOL), "", "on", True),
    (info("f", FieldType.JSON), "1", "1.0", 1.0),
    (info("f", FieldType.STR, nullable=True), "x", "", None),
    (info("f", FieldType.DATETIME), "2026-12-01T10:30:05.123", "2026-12-01T10:30:05.124",
     datetime(2026, 12, 1, 10, 30, 5, 124000, tzinfo=UTC)),
])
def test_changed_value_is_written(field, initial_text, submitted, expected):
    form = [editable(field)]
    result = parse_form(form, {} if submitted is None else {"f": submitted}, {"f": initial_text})
    assert result.ok and result.data == {"f": expected} and type(result.data["f"]) is type(expected)


def test_changed_value_is_still_validated():
    form = [editable(info("f", FieldType.INT))]
    assert parse_form(form, {"f": "x"}, {"f": "1"}).errors == {"f": "Enter a whole number."}


@pytest.mark.parametrize("field, stored, submitted, expected", [
    (info("f", FieldType.STR), "a ", "a", "a"),
    (info("f", FieldType.STR, nullable=True), "   ", "", None),
    (info("f", FieldType.STR, nullable=True), " x ", "x", "x"),
])
def test_correcting_a_value_the_form_could_not_produce_is_written(field, stored, submitted, expected):
    form = [editable(field)]
    initial = initial_values(form, {"f_col": stored})
    assert initial == {"f": stored}
    assert parse_form(form, {"f": submitted}, initial).data == {"f": expected}
    assert parse_form(form, initial, initial).data == {}


@pytest.mark.parametrize("field, initial_text, submitted", [
    (info("f", FieldType.FLOAT), "1.0", "1"),
    (info("f", FieldType.DATETIME), "2026-12-01T10:30:05", "2026-12-01T15:30:05+05:00"),
    (info("f", FieldType.DATETIME), "2026-12-01T10:30:05", "2026-12-01T10:30:05.000"),
])
def test_equal_value_against_a_canonical_initial_is_unchanged(field, initial_text, submitted):
    assert parse_form([editable(field)], {"f": submitted}, {"f": initial_text}).data == {}


def test_lone_carriage_return_survives_an_untouched_save():
    form = [editable(info("f", FieldType.TEXT))]
    initial = initial_values(form, {"f_col": "a\rb"})
    assert parse_form(form, {"f": "a\r\nb"}, initial).data == {}
    assert parse_form(form, {"f": "a\rb"}, initial).data == {}
    assert parse_form(form, {"f": "a\r\nc"}, initial).data == {"f": "a\nc"}


def test_initial_plays_no_part_for_a_new_object():
    form = [editable(info("f", FieldType.STR), is_new=True)]
    assert parse_form(form, {"f": "same"}, {"f": "same"}).data == {"f": "same"}


def test_blank_character_key_is_required_on_create(kinds_site):
    fields = form_fields(kinds_site.get("kinds.CharKey"), set(), is_new=True, view_only=False)
    assert parse_form(fields, {"code": ""}).errors == {"code": "This field is required."}
    assert parse_form(fields, {}).errors == {"code": "This field is required."}
    assert parse_form(fields, {"code": " k "}).data == {"code": "k"}


def test_blank_key_with_a_default_is_omitted_on_create(kinds_site):
    fields = form_fields(kinds_site.get("kinds.Gadget"), set(), is_new=True, view_only=False)
    result = parse_form(fields, {"id": "", "code": "g"})
    assert result.ok and "id" not in result.data and result.data["code"] == "g"


def test_non_text_submission_is_a_field_error():
    class Upload:
        filename = "x.txt"

    form = [editable(info("f", FieldType.STR)), editable(info("flag", FieldType.BOOL))]
    result = parse_form(form, {"f": Upload(), "flag": Upload()})
    assert result.errors == {"f": "Enter a valid value.", "flag": "Enter a valid value."}
    assert result.raw == {"f": "", "flag": ""} and result.data == {}


@pytest.mark.parametrize("kind, raw, message", [
    (FieldType.DATETIME, "0001-01-01T00:00+05:00", "Enter a valid date and time."),
    (FieldType.DATETIME, "9999-12-31T23:59-05:00", "Enter a valid date and time."),
    (FieldType.STR, "a\x00b", "Null characters are not allowed."),
    (FieldType.TEXT, "a\x00b", "Null characters are not allowed."),
    (FieldType.FK, "1\x00", "Null characters are not allowed."),
    (FieldType.STR, "a\ud800", "Enter valid text."),
    (FieldType.TEXT, "\udfff", "Enter valid text."),
    (FieldType.FK, "\ud800", "Enter valid text."),
    (FieldType.JSON, '"a\\u0000"', "Enter valid JSON."),
    (FieldType.JSON, '{"k\\u0000": 1}', "Enter valid JSON."),
    (FieldType.JSON, '["\\ud800"]', "Enter valid JSON."),
    (FieldType.JSON, '{"\\udfff": 1}', "Enter valid JSON."),
    (FieldType.JSON, '[{"a": ["\\u0000"]}]', "Enter valid JSON."),
    (FieldType.JSON, "1e400", "Enter valid JSON."),
    (FieldType.JSON, "[1e999]", "Enter valid JSON."),
    (FieldType.JSON, "-1e999", "Enter valid JSON."),
    (FieldType.INT, "9223372036854775808", "Enter a smaller number."),
    (FieldType.INT, "-9223372036854775809", "Enter a smaller number."),
    (FieldType.INT, "1" * 30, "Enter a smaller number."),
])
def test_values_the_database_would_reject(kind, raw, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_field(info("f", kind), raw)


def test_unbounded_int_accepts_the_int64_range():
    field = info("f", FieldType.INT)
    assert parse_field(field, "9223372036854775807") == 2**63 - 1
    assert parse_field(field, "-9223372036854775808") == -(2**63)
    assert parse_field(field, "-0000000000000000000000001") == -1


@pytest.mark.parametrize("raw, message", [
    ("123456789.00", "Enter a number between -99999999.99 and 99999999.99."),
    ("-100000000", "Enter a number between -99999999.99 and 99999999.99."),
    ("1.234", "At most 2 decimal places."),
    ("1" * 40, "Enter a number between -99999999.99 and 99999999.99."),
])
def test_decimal_limits_from_the_adapter(book_fields, raw, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_field(book_fields["price"], raw)


def test_decimal_within_limits(book_fields):
    assert parse_field(book_fields["price"], "99999999.99") == Decimal("99999999.99")
    assert parse_field(book_fields["price"], "1.230") == Decimal("1.230")


@pytest.mark.parametrize("model, name, raw, message", [
    (Gadget, "small", "32768", "Enter a whole number between -32768 and 32767."),
    (Gadget, "small", "-32769", "Enter a whole number between -32768 and 32767."),
    (Gadget, "count", "2147483648", "Enter a whole number between -2147483648 and 2147483647."),
    (Gadget, "big", "9223372036854775808", "Enter a whole number between -9223372036854775808 and 9223372036854775807."),
    (Gadget, "big", "9" * 25, "Enter a whole number between -9223372036854775808 and 9223372036854775807."),
    (SmallKey, "id", "40000", "Enter a whole number between -32768 and 32767."),
    (BigKey, "id", "-9223372036854775809", "Enter a whole number between -9223372036854775808 and 9223372036854775807."),
])
def test_int_limits_from_the_adapter(kinds_db, adapter, model, name, raw, message):
    field = next(f for f in adapter.describe(model) if f.name == name)
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_field(field, raw)
    assert parse_field(field, str(field.max_value)) == field.max_value


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no")


@pytest.mark.parametrize("kind, value, text", [
    (FieldType.DATETIME, datetime(1, 1, 1, 0, 0, tzinfo=timezone(timedelta(hours=5))), "0001-01-01T00:00:00"),
    (FieldType.DATETIME, datetime(9999, 12, 31, 23, 59, tzinfo=timezone(timedelta(hours=-5))), "9999-12-31T23:59:00"),
    (FieldType.TIME, timedelta(hours=1, minutes=2), "1:02:00"),
    (FieldType.DATE, "not a date", "not a date"),
    (FieldType.JSON, {1, 2}, "{1, 2}"),
    (FieldType.DATETIME, Unprintable(), ""),
])
def test_initial_values_never_raise(kind, value, text):
    form = [editable(info("f", kind))]
    assert initial_values(form, {"f_col": value}) == {"f": text}


def test_new_form_shows_static_defaults(site):
    fields = form_fields(site.get("models.Account"), site.sensitive_fields("models.Account"), is_new=True, view_only=False)
    initial = initial_values(fields, {})
    assert initial["is_active"] == "on" and initial["is_superuser"] == "" and initial["email"] == ""


def test_existing_form_ignores_defaults(site):
    fields = form_fields(site.get("models.Account"), set(), is_new=False, view_only=False)
    assert initial_values(fields, {"is_active": False})["is_active"] == ""


async def test_new_form_submitted_unchanged_keeps_the_defaults(site, adapter):
    fields = form_fields(site.get("models.Account"), site.sensitive_fields("models.Account"), is_new=True, view_only=False)
    initial = initial_values(fields, {})
    kept = parse_form(fields, {**initial, "email": "kept@b.uz"})
    assert kept.ok and (await adapter.create(Account, kept.data)).is_active is True
    unticked = {key: value for key, value in initial.items() if key != "is_active"}
    cleared = parse_form(fields, {**unticked, "email": "cleared@b.uz"})
    assert cleared.ok and (await adapter.create(Account, cleared.data)).is_active is False
    assert (await Account.get(email="kept@b.uz")).is_active is True
    assert (await Account.get(email="cleared@b.uz")).is_active is False


async def test_new_form_prefills_str_and_enum_defaults(kinds_site, adapter):
    fields = form_fields(kinds_site.get("kinds.Preset"), set(), is_new=True, view_only=False)
    initial = initial_values(fields, {})
    assert initial == {"id": "", "state": "pending", "level": "2", "enabled": "on", "serial": "", "note": ""}
    by_name = {f.info.name: f for f in fields}
    assert ("2", "high") in by_name["level"].options
    result = parse_form(fields, {**initial, "note": "n"})
    assert result.ok and "serial" not in result.data and "id" not in result.data
    created = await adapter.create(Preset, result.data)
    stored = await Preset.get(id=created.id)
    assert (stored.state, stored.level, stored.enabled, stored.serial, stored.note) == ("pending", Level.high, True, 0, "n")


def _convert_with(adapter, models: dict[str, Any]):
    def convert(field: FieldInfo, text: str) -> Any:
        target = models[field.relation.target]
        if field.relation.target_pk == target._meta.pk_attr:
            return adapter.parse_pk(target, text)
        key_field = next(f for f in adapter.describe(target) if f.name == field.relation.target_pk)
        return parse_field(key_field, text)

    return convert


async def _seed_everything() -> None:
    tolstoy = await Author.create(name="Leo Tolstoy", bio="  Russian\nnovelist")
    await Author.create(name="No bio")
    penguin = await Publisher.create(name="Penguin")
    tag = await Tag.create(name="classic")
    rich = await Book.create(
        title="Война и мир", isbn="978-1", price=Decimal("9.90"), status=Status.published,
        published_on=date(1869, 1, 1), meta={"zeta": {"ключ": ["ä", 1.5, None]}, "alpha": [3, 1]},
        author=tolstoy, publisher=penguin,
    )
    await rich.tags.add(tag)
    await Book.create(title="", isbn="978-2", price=Decimal("0.00"), status=Status.draft, author=tolstoy)
    await Book.create(title="Neg", isbn="978-3", price=Decimal("-1.50"), status=Status.draft, author=tolstoy, meta=[])
    await Book.create(title="Ten", isbn="978-4", price=Decimal("10.00"), status=Status.draft, author=tolstoy, meta=0)
    await Review.create(body="", rating=-5, book=rich)
    await Review.create(body="Fine", rating=3)
    await Account.create(email="a@b.uz", password_hash="hash:pw", is_superuser=True, is_active=False, api_token="t")
    owner = await CharKey.create(code="ck-1")
    await CharKey.create(code="ck-2")
    gadget = await Gadget.create(
        code="g-1", count=-3, big=-(2**40), small=7, ratio=0.1,
        happened_at=datetime(2026, 12, 1, 15, 30, 5, 123000, tzinfo=timezone(timedelta(hours=5))),
        level=Level.high, duration=timedelta(hours=1), blob=b"\x00\x01", owner=owner,
    )
    other = await Gadget.create(code="g-2")
    await Sticker.create(gadget=gadget)
    await Pairing.create(left=gadget, right=other)
    await Profile.create(gadget=gadget, note="hello")
    await Profile.create(gadget=other)
    root = await Node.create(name="root")
    child = await Node.create(name="child", parent=root, guard=root)
    await Link.create(source=root, target=child, loose=child)
    await Link.create()
    await Preset.create(note="defaults")
    await Preset.create(state="", level=Level.low, enabled=False, serial=-1, note="set")


async def _seed_values_a_form_cannot_show() -> None:
    await Author.create(name="  spaced  ", bio="")
    await Review.create(body="line\r\nbreak", rating=1)
    await Gadget.create(
        code="g-micro", ratio=float("nan"),
        happened_at=datetime(2026, 12, 1, 10, 30, 5, 123456, tzinfo=UTC),
    )
    await Gadget.create(code="g-inf", ratio=float("inf"))
    await Profile.create(gadget=await Gadget.create(code="g-p"), note="")


def _all_admins(site: Site, excluded: frozenset[str] = frozenset()):
    for _, admins in site.groups(None):
        for admin in admins:
            if admin.info.key not in excluded:
                yield admin


async def _check_full_round_trip(admin, adapter, convert, obj) -> None:
    before = adapter.to_dict(obj)
    fields = form_fields(admin, admin.sensitive, is_new=False, view_only=False)
    result = parse_form(fields, initial_values(fields, before))
    resolve_fk_values(fields, result, convert)
    assert result.ok, (admin.info.key, result.errors)
    columns = {f.name: f.column for f in admin.fields}
    after_from_form = {**before, **{columns[name]: value for name, value in result.data.items()}}
    pk = adapter.pk_of(obj)
    assert build_change(
        "update", admin.info, pk, "x", before, after_from_form, admin.fields, admin.sensitive, {}, {}
    ) is None, (admin.info.key, pk)
    if not result.data:
        return
    await adapter.update(obj, dict(result.data))
    saved = adapter.to_dict(obj)
    reloaded = adapter.to_dict(await adapter.get(admin.info.model, pk))
    form_columns = [f.info for f in fields if not f.readonly]
    for after in (saved, reloaded):
        assert build_change(
            "update", admin.info, pk, "x", before, after, form_columns, admin.sensitive, {}, {}
        ) is None, (admin.info.key, pk, before, after)


async def test_form_text_round_trips_end_to_end(kinds_site, adapter):
    await _seed_everything()
    convert = _convert_with(adapter, {m.key: m.model for m in adapter.list_models()})
    checked = 0
    for admin in _all_admins(kinds_site, frozenset({"kinds.Profile"})):
        for obj in await admin.info.model.all():
            await _check_full_round_trip(admin, adapter, convert, obj)
            checked += 1
    assert checked >= 20


@pytest.mark.postgres
async def test_form_text_round_trips_for_a_one_to_one_keyed_model(kinds_site, adapter):
    await _seed_everything()
    convert = _convert_with(adapter, {m.key: m.model for m in adapter.list_models()})
    admin = kinds_site.get("kinds.Profile")
    profiles = await Profile.all()
    assert len(profiles) == 2
    for obj in profiles:
        await _check_full_round_trip(admin, adapter, convert, obj)


@pytest.mark.postgres
async def test_form_text_round_trips_for_a_time_field(kinds_site, adapter):
    convert = _convert_with(adapter, {m.key: m.model for m in adapter.list_models()})
    gadget = await Gadget.create(code="t", at_time=time(13, 45, 7, 250000, tzinfo=UTC))
    await _check_full_round_trip(kinds_site.get("kinds.Gadget"), adapter, convert, gadget)
    micro = await Gadget.create(code="t-micro", at_time=time(13, 45, 7, 250, tzinfo=UTC))
    before = adapter.to_dict(micro)
    fields = form_fields(kinds_site.get("kinds.Gadget"), set(), is_new=False, view_only=False)
    initial = initial_values(fields, before)
    assert initial["at_time"] == "13:45:07"
    assert parse_form(fields, initial, initial).data == {}


async def test_untouched_save_writes_nothing_end_to_end(kinds_site, adapter, count_queries):
    await _seed_everything()
    await _seed_values_a_form_cannot_show()
    checked = 0
    for admin in _all_admins(kinds_site):
        for obj in await admin.info.model.all():
            before = adapter.to_dict(obj)
            fields = form_fields(admin, admin.sensitive, is_new=False, view_only=False)
            initial = initial_values(fields, before)
            result = parse_form(fields, initial, initial)
            assert result.ok and result.data == {}, (admin.info.key, result.errors, result.data)
            with count_queries() as counter:
                await adapter.update(obj, result.data)
            assert counter.count == 0
            checked += 1
    assert checked >= 30


def _bounded(kind: FieldType, **limits) -> FieldInfo:
    import dataclasses

    return dataclasses.replace(info("f", kind), **limits)


@pytest.mark.parametrize("field, raw, message", [
    (_bounded(FieldType.INT, min_value=0), "-1", "Enter a whole number of at least 0."),
    (_bounded(FieldType.INT, max_value=10), "11", "Enter a whole number of at most 10."),
    (_bounded(FieldType.INT, min_value=0), "9223372036854775808", "Enter a smaller number."),
    (_bounded(FieldType.INT, max_value=10), "-9223372036854775809", "Enter a smaller number."),
    (_bounded(FieldType.INT, max_value=10), "9" * 25, "Enter a smaller number."),
    (_bounded(FieldType.DECIMAL, min_value=Decimal("0")), "-0.01", "Enter a number of at least 0."),
    (_bounded(FieldType.DECIMAL, max_value=Decimal("10")), "10.01", "Enter a number of at most 10."),
    (_bounded(FieldType.DECIMAL, max_value=Decimal("10"), decimal_places=1), "1.25", "At most 1 decimal places."),
    (_bounded(FieldType.DECIMAL), "1" * 41, "Enter a number with at most 40 digits."),
    (_bounded(FieldType.DECIMAL), "0." + "1" * 41, "Enter a number with at most 40 digits."),
    (_bounded(FieldType.DECIMAL), "-" + "9" * 5000, "Enter a number with at most 40 digits."),
])
def test_one_sided_bounds_and_size_caps_in_forms(field, raw, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        parse_field(field, raw)


@pytest.mark.parametrize("field, raw, value", [
    (_bounded(FieldType.INT, min_value=0), "9223372036854775807", 2**63 - 1),
    (_bounded(FieldType.INT, max_value=10), "-9223372036854775808", -(2**63)),
    (_bounded(FieldType.INT, max_value=10), "0" * 50 + "10", 10),
    (_bounded(FieldType.DECIMAL, min_value=Decimal("0")), "123456", Decimal("123456")),
    (_bounded(FieldType.DECIMAL, max_value=Decimal("10")), "-99999", Decimal("-99999")),
    (_bounded(FieldType.DECIMAL), "1" * 40, Decimal("1" * 40)),
    (_bounded(FieldType.DECIMAL), "000" + "1" * 37 + ".300", Decimal("1" * 37 + ".3")),
])
def test_one_sided_bounds_and_size_caps_accept_in_forms(field, raw, value):
    assert parse_field(field, raw) == value


def test_forms_and_values_agree_on_limits():
    from devadmin.core.values import parse_scalar

    cases = [
        (_bounded(FieldType.INT, min_value=0), ["-1", "0", "7", "9223372036854775808", "1" + "0" * 20]),
        (_bounded(FieldType.INT, max_value=10), ["11", "10", "-9223372036854775809"]),
        (_bounded(FieldType.DECIMAL, min_value=Decimal("0")), ["-0.01", "0", "5.5"]),
        (_bounded(FieldType.DECIMAL, max_value=Decimal("10"), decimal_places=2), ["10.01", "10", "1.005", "1.500"]),
        (_bounded(FieldType.DECIMAL), ["1" * 40, "1" * 41, "0." + "1" * 40]),
    ]
    for field, texts in cases:
        for text in texts:
            outcomes = []
            for parse in (parse_field, parse_scalar):
                try:
                    outcomes.append(parse(field, text))
                except ValueError:
                    outcomes.append("rejected")
            assert outcomes[0] == outcomes[1], (field.min_value, field.max_value, text, outcomes)


@pytest.mark.parametrize("raw, message", [
    ("1." + "1" * 45, "At most 2 decimal places."),
    ("-0." + "0" * 60 + "1", "At most 2 decimal places."),
    ("1" * 41, "Enter a number between -99999999.99 and 99999999.99."),
])
def test_a_long_decimal_gets_a_true_message(book_fields, raw, message):
    with pytest.raises(ValueError, match="^" + re.escape(message) + "$"):
        parse_field(book_fields["price"], raw)


def test_a_too_long_decimal_inside_wide_bounds_gets_the_size_message():
    field = _bounded(FieldType.DECIMAL, min_value=Decimal("-1e50"), max_value=Decimal("1e50"), decimal_places=2)
    with pytest.raises(ValueError, match="^Enter a number with at most 40 digits\\.$"):
        parse_field(field, "1" * 41)
    with pytest.raises(ValueError, match="^At most 2 decimal places\\.$"):
        parse_field(field, "1" * 41 + ".123")


BERLIN = ZoneInfo("Europe/Berlin")
TASHKENT = ZoneInfo("Asia/Tashkent")


@pytest.mark.parametrize("text, zone, expected", [
    ("2026-12-01T15:30", TASHKENT, datetime(2026, 12, 1, 10, 30, tzinfo=UTC)),
    ("2026-12-01T15:30:05.25", TASHKENT, datetime(2026, 12, 1, 10, 30, 5, 250000, tzinfo=UTC)),
    ("2026-12-01T15:30:05Z", TASHKENT, datetime(2026, 12, 1, 15, 30, 5, tzinfo=UTC)),
    ("2026-12-01T15:30+01:00", TASHKENT, datetime(2026, 12, 1, 14, 30, tzinfo=UTC)),
    ("2026-07-01T12:00", BERLIN, datetime(2026, 7, 1, 10, 0, tzinfo=UTC)),
    ("2026-12-01T12:00", BERLIN, datetime(2026, 12, 1, 11, 0, tzinfo=UTC)),
    ("2026-10-25T02:30", BERLIN, datetime(2026, 10, 25, 0, 30, tzinfo=UTC)),
    ("2026-10-25T02:30+01:00", BERLIN, datetime(2026, 10, 25, 1, 30, tzinfo=UTC)),
    ("2026-03-29T03:00", BERLIN, datetime(2026, 3, 29, 1, 0, tzinfo=UTC)),
])
def test_a_typed_date_time_is_read_in_the_display_zone(text, zone, expected):
    value = parse_field(info("f", FieldType.DATETIME), text, zone=zone)
    assert value == expected and value.utcoffset() == timedelta(0)


@pytest.mark.parametrize("text", ["2026-03-29T02:00", "2026-03-29T02:30", "2026-03-29T02:59:59.999"])
def test_a_time_the_clocks_skip_is_refused(text):
    with pytest.raises(ValueError, match="^This time does not exist in Europe/Berlin: the clocks skip it\\.$"):
        parse_field(info("f", FieldType.DATETIME), text, zone=BERLIN)
    assert parse_form([editable(info("f", FieldType.DATETIME))], {"f": text}, zone=BERLIN).errors == {
        "f": "This time does not exist in Europe/Berlin: the clocks skip it."
    }


def test_a_date_time_out_of_range_in_the_display_zone_is_refused():
    with pytest.raises(ValueError, match="^Enter a valid date and time\\.$"):
        parse_field(info("f", FieldType.DATETIME), "0001-01-01T00:00", zone=TASHKENT)


def test_time_and_date_fields_ignore_the_display_zone():
    assert parse_field(info("t", FieldType.TIME), "13:45", zone=TASHKENT) == time(13, 45, tzinfo=UTC)
    assert parse_field(info("d", FieldType.DATE), "2026-12-01", zone=TASHKENT) == date(2026, 12, 1)
    fields = [editable(info("t", FieldType.TIME)), editable(info("d", FieldType.DATE))]
    row = {"t_col": time(23, 30, tzinfo=UTC), "d_col": date(2026, 12, 1)}
    assert initial_values(fields, row, zone=TASHKENT) == {"t": "23:30:00", "d": "2026-12-01"}


def test_initial_values_show_aware_date_times_in_the_display_zone():
    fields = [
        editable(info("utc", FieldType.DATETIME)),
        editable(info("offset", FieldType.DATETIME)),
        editable(info("naive", FieldType.DATETIME)),
        editable(info("first", FieldType.DATETIME)),
        editable(info("second", FieldType.DATETIME)),
    ]
    row = {
        "utc_col": datetime(2026, 12, 1, 10, 30, 5, 123000, tzinfo=UTC),
        "offset_col": datetime(2026, 12, 1, 15, 30, tzinfo=timezone(timedelta(hours=5))),
        "naive_col": datetime(2026, 12, 1, 10, 30),
        "first_col": datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
        "second_col": datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
    }
    assert initial_values(fields, row, zone=BERLIN) == {
        "utc": "2026-12-01T11:30:05.123",
        "offset": "2026-12-01T11:30:00",
        "naive": "2026-12-01T10:30:00",
        "first": "2026-10-25T02:30:00",
        "second": "2026-10-25T02:30:00",
    }


@pytest.mark.parametrize("moment", [
    datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
    datetime(2026, 10, 25, 1, 30, tzinfo=UTC),
    datetime(2026, 10, 25, 1, 0, tzinfo=UTC),
    datetime(2026, 3, 29, 0, 59, 59, 999000, tzinfo=UTC),
    datetime(2026, 3, 29, 1, 0, tzinfo=UTC),
    datetime(2026, 7, 1, 12, 0, 1, 500000, tzinfo=UTC),
])
@pytest.mark.parametrize("zone", [BERLIN, TASHKENT, UTC])
def test_an_untouched_date_time_stays_unchanged_in_any_zone(moment, zone):
    form = [editable(info("f", FieldType.DATETIME))]
    initial = initial_values(form, {"f_col": moment}, zone=zone)
    assert parse_form(form, initial, initial, zone=zone).data == {}
    shortened = initial["f"].removesuffix(":00")
    assert parse_form(form, {"f": shortened}, initial, zone=zone).data == {}


def test_a_changed_date_time_is_written_as_the_instant_typed_in_the_display_zone():
    form = [editable(info("f", FieldType.DATETIME))]
    initial = initial_values(form, {"f_col": datetime(2026, 12, 1, 10, 30, tzinfo=UTC)}, zone=TASHKENT)
    assert initial == {"f": "2026-12-01T15:30:00"}
    result = parse_form(form, {"f": "2026-12-01T16:30"}, initial, zone=TASHKENT)
    assert result.data == {"f": datetime(2026, 12, 1, 11, 30, tzinfo=UTC)}


NEW_YORK = ZoneInfo("America/New_York")


@pytest.mark.parametrize("zone, moment, shown, typed, expected", [
    (TASHKENT, datetime.max.replace(tzinfo=UTC), "9999-12-31T23:59:59.999", "9999-12-31T12:00",
     datetime(9999, 12, 31, 12, 0, tzinfo=UTC)),
    (NEW_YORK, datetime.min.replace(tzinfo=UTC), "0001-01-01T00:00:00", "0001-01-01T05:00",
     datetime(1, 1, 1, 5, 0, tzinfo=UTC)),
])
def test_a_date_time_the_zone_cannot_hold_is_edited_in_utc(zone, moment, shown, typed, expected):
    form = [editable(info("f", FieldType.DATETIME)), editable(info("g", FieldType.DATETIME))]
    row = {"f_col": moment, "g_col": datetime(2026, 12, 1, 10, 30, tzinfo=UTC)}
    zones = field_zones(form, row, zone)
    assert zones == {"f": UTC, "g": zone}
    initial = initial_values(form, row, zone)
    assert initial["f"] == shown
    assert parse_form(form, initial, initial, zone, zones).data == {}
    edited = parse_form(form, {**initial, "f": typed}, initial, zone, zones)
    assert edited.ok and edited.data == {"f": expected}
    moved = parse_form(form, {**initial, "g": "2026-12-01T12:00"}, initial, zone, zones)
    assert moved.data == {"g": datetime(2026, 12, 1, 12, 0, tzinfo=zone).astimezone(UTC)}


def test_field_zones_follow_the_defaults_of_a_new_object():
    late = dataclasses.replace(info("f", FieldType.DATETIME, has_default=True), default=datetime.max.replace(tzinfo=UTC))
    form = [editable(late, is_new=True), editable(info("g", FieldType.STR), is_new=True)]
    assert field_zones(form, {}, TASHKENT) == {"f": UTC, "g": TASHKENT}


def test_a_stored_json_value_too_deep_to_write_as_text_is_unreadable_not_a_crash():
    from devadmin.adapters.base import FieldInfo, FieldType
    from devadmin.core.forms import UNREADABLE, stored_text, stored_value

    info = FieldInfo("meta", "Meta", FieldType.JSON, True, False, False, True, None, None, False, None, "meta")
    value: list = []
    for _ in range(5000):
        value = [value]
    with pytest.raises(ValueError, match=UNREADABLE):
        stored_text(info, value)
    with pytest.raises(ValueError):
        stored_value(info, value)
