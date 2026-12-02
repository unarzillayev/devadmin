from zoneinfo import ZoneInfo

import pytest

from devadmin.adapters.base import FieldInfo, FieldType
from devadmin.history.records import ChangeRecord
from devadmin.history.render import printable_line, printable_text, render_change

PERSIAN = "می‌خواهم"
FAMILY = "\U0001f468‍\U0001f469‍\U0001f467"


def _field(name: str, kind: FieldType) -> FieldInfo:
    return FieldInfo(
        name=name,
        label=name.capitalize(),
        type=kind,
        nullable=True,
        pk=False,
        unique=False,
        editable=True,
        max_length=None,
        choices=None,
        has_default=False,
        relation=None,
        column=name,
    )


FIELDS = [_field("title", FieldType.STR), _field("author", FieldType.FK)]


def _change(changes, field_labels) -> ChangeRecord:
    return ChangeRecord(
        model_key="models.Book",
        object_pk="1",
        object_repr="Old",
        op="update",
        changes=changes,
        snapshot={},
        field_labels=field_labels,
    )


@pytest.mark.parametrize("text", [PERSIAN, FAMILY, f"{PERSIAN} {FAMILY}"])
def test_joiners_in_ordinary_text_come_through_unchanged(text):
    assert printable_line(text) == text
    assert printable_text(text) == text
    change = _change(
        {
            "title": {"old": text, "new": f"x{text}y"},
            "author": {"old": {"pk": 1, "repr": text}, "new": {"pk": 2, "repr": f"by {text}"}},
        },
        {"title": {"label": f"Title {text}", "type": "str"}, "author": {"label": "Author", "type": "fk"}},
    )
    title, author = render_change(change, FIELDS)
    assert (title.label, title.old, title.new) == (f"Title {text}", text, f"x{text}y")
    assert (author.old, author.new) == (f"{text} (#1)", f"by {text} (#2)")


@pytest.mark.parametrize(
    "character",
    [
        "​", "‎", "‏", "؜", "﻿",
        "‪", "‫", "‬", "‭", "‮", "⁦", "⁧", "⁨", "⁩",
        "\x00", "\x1b", "\x7f", "\x85", " ", " ",
    ],
    ids=lambda character: f"U+{ord(character):04X}",
)
def test_invisible_and_direction_characters_are_still_replaced(character):
    assert printable_line(f"a{character}b") == "a�b"
    assert printable_text(f"a{character}b") == "a�b"
    change = _change(
        {"title": {"old": f"x{character}y", "new": "ok"}, "author": {"old": None, "new": {"pk": 1, "repr": f"r{character}s"}}},
        {"title": {"label": "Title", "type": "str"}, "author": {"label": "Author", "type": "fk"}},
    )
    title, author = render_change(change, FIELDS)
    assert title.old == "x�y" and author.new == "r�s (#1)"


def test_values_keep_tab_newline_and_carriage_return_but_lines_do_not():
    assert printable_text("a\tb\nc\rd") == "a\tb\nc\rd"
    assert printable_line("a\tb\nc\rd") == "a�b�c�d"


MOMENTS = [_field("title", FieldType.STR), _field("at", FieldType.DATETIME), _field("on", FieldType.DATE)]
MOMENT_LABELS = {
    "title": {"label": "Title", "type": "str"},
    "at": {"label": "At", "type": "datetime"},
    "on": {"label": "On", "type": "date"},
}


def test_stored_date_times_are_shown_in_the_display_zone():
    change = _change(
        {
            "title": {"old": "2026-12-01T10:30:00+00:00", "new": "x"},
            "at": {"old": "2026-12-01T10:30:00+00:00", "new": "2026-12-01T10:30:05.123456+05:00"},
            "on": {"old": "2026-12-01", "new": None},
        },
        MOMENT_LABELS,
    )
    title, at, on = render_change(change, MOMENTS, zone=ZoneInfo("Asia/Tashkent"))
    assert title.old == "2026-12-01T10:30:00+00:00"
    assert (at.old, at.new) == ("2026-12-01T15:30:00+05:00", "2026-12-01T10:30:05.123456+05:00")
    assert (on.old, on.new) == ("2026-12-01", "-")


@pytest.mark.parametrize("stored, shown", [
    ("2026-12-01T10:30:00", "2026-12-01T10:30:00"),
    ("not a date", "not a date"),
    ("9999-12-31T23:00:00+00:00", "9999-12-31T23:00:00+00:00"),
    (17, "17"),
])
def test_naive_and_unreadable_date_times_are_shown_as_stored(stored, shown):
    change = _change({"at": {"old": None, "new": stored}}, MOMENT_LABELS)
    (at,) = render_change(change, MOMENTS, zone=ZoneInfo("Asia/Tashkent"))
    assert at.new == shown


def test_a_delete_snapshot_shows_date_times_in_the_display_zone():
    change = ChangeRecord(
        model_key="models.Book",
        object_pk="1",
        object_repr="Old",
        op="delete",
        changes={},
        snapshot={"at": "2026-10-25T01:30:00+00:00"},
        field_labels=MOMENT_LABELS,
    )
    (at,) = render_change(change, MOMENTS, zone=ZoneInfo("Europe/Berlin"))
    assert at.old == "2026-10-25T02:30:00+01:00"


def test_a_date_time_already_in_the_display_zone_keeps_its_stored_text():
    change = _change({"at": {"old": "2026-12-01T10:30:00+00:00", "new": "2026-12-01T10:30:00.5+00:00"}}, MOMENT_LABELS)
    (at,) = render_change(change, MOMENTS)
    assert (at.old, at.new) == ("2026-12-01T10:30:00+00:00", "2026-12-01T10:30:00.5+00:00")


# Many-to-many links


def _links_change(op, changes=None, snapshot=None, labels=None):
    return ChangeRecord(
        model_key="models.Book",
        object_pk="1",
        object_repr="Old",
        op=op,
        changes=changes or {},
        snapshot=snapshot or {},
        field_labels=labels or {"tags": {"label": "Tags", "type": "m2m"}},
    )


LINK_FIELDS = [_field("tags", FieldType.M2M)]


def test_a_link_change_shows_what_was_removed_and_added():
    old = [{"pk": 1, "repr": "classic"}, {"pk": 2, "repr": "russian"}]
    new = [{"pk": 2, "repr": "russian"}, {"pk": 3, "repr": None}]
    [row] = render_change(_links_change("update", {"tags": {"old": old, "new": new}}), LINK_FIELDS)
    assert (row.label, row.old, row.new) == ("Tags", "Removed: classic (#1)", "Added: #3")
    [created] = render_change(_links_change("create", {"tags": {"old": [], "new": old}}), LINK_FIELDS)
    assert (created.old, created.new) == ("-", "Added: classic (#1), russian (#2)")


def test_a_delete_shows_its_links_and_the_links_to_it():
    from devadmin.history.render import linked_from_rows

    snapshot = {"tags": [{"pk": 1, "repr": "clas‮sic"}], "topics": {"count": 900}}
    labels = {"tags": {"label": "Tags", "type": "m2m"}, "topics": {"label": "Topics", "type": "m2m"}}
    rows = render_change(_links_change("delete", snapshot=snapshot, labels=labels), LINK_FIELDS)
    assert [(row.label, row.old, row.removed) for row in rows] == [
        ("Tags", "clas�sic (#1)", False),
        ("Topics", "900 links, too many to record", True),
    ]
    change = _links_change(
        "delete",
        changes={"linked_from": [
            {"model": "models.Review", "field": "books", "rows": [{"pk": 7, "repr": "R"}]},
            {"model": "models.Shelf", "field": "books", "count": 600},
            "junk",
        ]},
    )
    shown = linked_from_rows(change, lambda model, field: f"{model}/{field}")
    assert [(row.label, row.old) for row in shown] == [
        ("models.Review/books", "R (#7)"),
        ("models.Shelf/books", "600 links, too many to record"),
    ]
    assert linked_from_rows(_links_change("update", {"tags": {"old": [], "new": []}}), str) == []


def test_unreadable_link_values_fall_back_to_their_text():
    [row] = render_change(_links_change("update", {"tags": {"old": "x", "new": [1]}}), LINK_FIELDS)
    assert (row.old, row.new) == ("x", "[1]")
    [sensitive] = render_change(_links_change("update", {"tags": {"changed": True}}), LINK_FIELDS)
    assert sensitive.sensitive
